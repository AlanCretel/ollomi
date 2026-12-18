from selfhost.extraction import normalize_extraction


def test_extraction_preserves_explicit_data_without_promoting_ambiguous_dates():
    transcript = "Ana dijo: Envío el presupuesto el 2026-10-01 a las 10:00. La reunión será mañana."
    result = normalize_extraction(
        {
            "title": "Presupuesto",
            "category": "work",
            "action_items": [
                {
                    "description": "Enviar el presupuesto",
                    "assignee": "Ana",
                    "due_at": "2026-10-01T10:00:00+02:00",
                    "priority": "high",
                    "tags": ["ventas", "ventas"],
                    "source_quote": "Envío el presupuesto el 2026-10-01 a las 10:00.",
                }
            ],
            "events": [
                {
                    "title": "Reunión",
                    "start_at": "2026-10-02T09:00:00",  # No timezone: never schedule it.
                    "date_text": "mañana",
                    "attendees": ["Ana"],
                }
            ],
            "memories": [{"content": "Ana prepara presupuestos", "source_quote": "Ana dijo"}],
            "goals": [{"title": "Cerrar la venta", "target_at": "not-a-date"}],
            "people": [{"name": "Ana", "role": "ventas"}],
        },
        transcript,
    )

    task = result["action_items"][0]
    assert task["due_at"] == "2026-10-01T10:00:00+02:00"
    assert task["priority"] == "high"
    assert task["tags"] == ["ventas"]
    assert task["source_quote"].startswith("Envío")
    assert result["events"][0]["start_at"] is None
    assert result["events"][0]["date_text"] == "mañana"
    assert result["goals"][0]["target_at"] is None
    assert result["category"] == "work"


def test_extraction_drops_invalid_objects_and_keeps_legacy_string_results():
    result = normalize_extraction(
        {
            "action_items": ["Llamar a Marta", ""],
            "memories": ["Marta prefiere correo"],
            "events": [{"title": "Sin fecha"}],
            "decisions": [{"description": ""}],
        },
        "Llamar a Marta. Marta prefiere correo.",
    )

    assert [item["description"] for item in result["action_items"]] == ["Llamar a Marta"]
    assert [item["content"] for item in result["memories"]] == ["Marta prefiere correo"]
    assert result["events"] == []
    assert result["decisions"] == []


def test_finish_conversation_persists_export_ready_records(client, admin, monkeypatch):
    created = client.post(
        "/v1/conversations",
        headers=admin,
        json={"transcript_segments": [{"text": "Plan explícito", "start": 0, "end": 1}]},
    ).json()
    from selfhost import worker
    from selfhost.db import Record, transaction

    result = normalize_extraction(
        {
            "title": "Plan",
            "overview": "Resumen",
            "category": "work",
            "action_items": [{"description": "Enviar propuesta", "due_at": "2026-10-01T10:00:00+02:00"}],
            "events": [{"title": "Reunión", "start_at": "2026-10-02T10:00:00+02:00"}],
            "decisions": [{"description": "Usar CalDAV"}],
            "memories": [{"content": "El equipo usa CalDAV"}],
            "goals": [{"title": "Publicar integración"}],
        },
        "Plan explícito",
    )
    monkeypatch.setattr(worker, "enrichment", lambda *args, **kwargs: result)
    job = worker.claim(created["job_id"])
    worker.finish_conversation(job, [{"text": "Plan explícito"}])

    with transaction() as db:
        rows = list(db.query(Record).filter(Record.user_id == job.user_id))
        kinds = {row.kind for row in rows}
        task = next(row for row in rows if row.kind == "task")
        conversation = next(row for row in rows if row.kind == "conversation")
    assert {"task", "memory", "goal", "calendar_event", "decision"} <= kinds
    assert task.data["due_at"] == "2026-10-01T10:00:00+02:00"
    assert conversation.data["structured"]["events"][0]["title"] == "Reunión"


def test_summary_follows_the_user_language_not_the_prompt_language(monkeypatch):
    import json

    from selfhost import worker

    prompts = []

    def fake_completion(profile, messages, **kwargs):
        prompts.append(messages[0]["content"])
        return {"content": json.dumps({"overview": "Résumé"})}

    monkeypatch.setattr(worker, "completion", fake_completion)
    segments = [{"speaker": "SPEAKER_0", "text": "Bonjour"}]
    context = {"reference_time": "2026-12-18T10:00:00+00:00", "time_zone": "Europe/Paris"}

    result = worker.enrichment({}, segments, language="fr-FR", **context)
    assert "in French" in prompts[-1]
    assert result["title"] == "Conversation"
    worker.enrichment({}, segments, language="auto", **context)
    assert "same language as the transcript" in prompts[-1]
    assert worker.enrichment({}, [], language="fr", **context)["title"] == "Aucune voix détectée"


def test_every_label_exists_in_every_language():
    from selfhost.localization import LABELS, label

    assert all(set(values) == set(LABELS["es"]) for values in LABELS.values())
    assert label("new_conversation", "auto") == "Nueva conversación"
    assert label("new_conversation", "fr_FR") == "Nouvelle conversation"
    assert label("new_conversation", "de") == "New conversation"


def _finish(client, admin, monkeypatch, raw, text):
    from selfhost import worker

    created = client.post(
        "/v1/conversations",
        headers=admin,
        json={"transcript_segments": [{"text": text, "start": 0, "end": 1}]},
    ).json()
    monkeypatch.setattr(worker, "enrichment", lambda *args, **kwargs: normalize_extraction(raw, text))
    job = worker.claim(created["job_id"])
    worker.finish_conversation(job, [{"text": text}])
    return client.get("/v1/conversations/" + job.payload["conversation_id"], headers=admin).json()


def test_uninteresting_conversation_is_hidden_but_kept(client, admin, monkeypatch):
    hidden = _finish(client, admin, monkeypatch, {"title": "Chanson", "worth_keeping": False}, "la la la")
    assert hidden["discarded"] is True
    assert hidden["status"] == "completed"
    assert hidden["transcript_segments"][0]["text"] == "la la la"


def test_extracted_facts_outweigh_the_models_verdict(client, admin, monkeypatch):
    raw = {"title": "Pain", "worth_keeping": False, "action_items": [{"description": "Acheter du pain"}]}
    assert _finish(client, admin, monkeypatch, raw, "acheter du pain")["discarded"] is False
    # A model that does not answer the question must never hide anything.
    assert _finish(client, admin, monkeypatch, {"title": "Bonjour"}, "bonjour")["discarded"] is False
