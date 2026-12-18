import 'dart:convert';
import 'dart:io';

import 'package:path_provider/path_provider.dart';
import 'package:shared_preferences/shared_preferences.dart';

import 'package:omi/backend/preferences.dart';
import 'package:omi/backend/schema/bt_device/bt_device.dart';
import 'package:omi/services/auth_service.dart';
import 'package:omi/services/wals.dart';
import 'package:omi/utils/batch_recording.dart';
import 'package:omi/utils/logger.dart';

class WalFileManager {
  static const String _walFileName = 'wals.json';
  static const String _walBackupFileName = 'wals_backup.json';
  static const String _legacyPendingFilesKey = 'flash_page_pending_uploads';
  static const String _migrationCompletedKey = 'limitless_wal_migration_v1';

  static File? _walFile;
  static File? _walBackupFile;

  /// Accounts whose stored list was read since [init]. Until then a caller's
  /// list is incomplete and [saveWals] must not treat absence as deletion.
  static final Set<String> _ownersRead = {};

  static Future<void> init() async {
    _ownersRead.clear();
    final directory = await getApplicationDocumentsDirectory();
    _walFile = File('${directory.path}/$_walFileName');
    _walBackupFile = File('${directory.path}/$_walBackupFileName');
  }

  static Future<List<Wal>> loadWals() async {
    if (_walFile == null) {
      await init();
    }

    final owner = Wal.currentStorageOwner;
    _ownersRead.add(owner);
    if (_walFile == null || !_walFile!.existsSync()) {
      Logger.debug('WAL file does not exist, returning empty list');
      return [];
    }

    final content = await _walFile!.readAsString();
    if (content.isEmpty) {
      Logger.debug('WAL file is empty, returning empty list');
      return [];
    }

    dynamic jsonData;
    try {
      jsonData = jsonDecode(content);
    } on FormatException catch (e) {
      Logger.debug('WAL file is corrupted ($e), trying backup');
      return await _loadFromBackup();
    }
    if (jsonData is! Map<String, dynamic> || jsonData['wals'] is! List) {
      Logger.debug('Invalid WAL file format, returning empty list');
      return [];
    }

    final walsList = jsonData['wals'] as List;
    return Wal.fromJsonList(walsList).where((wal) => wal.storageOwner == owner).toList();
  }

  static Future<bool> saveWals(List<Wal> wals) async {
    if (_walFile == null) {
      await init();
    }

    if (_walFile == null) {
      Logger.debug('WAL file is null, cannot save');
      return false;
    }

    await _createBackup();

    final owner = Wal.currentStorageOwner;
    final List<dynamic> preserved = [];
    if (await _walFile!.exists()) {
      final previous = jsonDecode(await _walFile!.readAsString()) as Map<String, dynamic>;
      // An app started signed out loads no list. After the user signs in, a
      // save must add to their stored recordings instead of replacing them.
      final unread = !_ownersRead.contains(owner);
      final ids = wals.map((wal) => wal.id).toSet();
      preserved.addAll(
        (previous['wals'] as List).where(
          (wal) =>
              wal['storage_owner'] != owner ||
              (unread && !ids.contains('${wal['device'] ?? 'phone'}_${wal['timer_start']}')),
        ),
      );
    } else {
      _ownersRead.add(owner);
    }
    final jsonData = {
      'version': 1,
      'timestamp': DateTime.now().millisecondsSinceEpoch,
      'wals': [...preserved, ...wals.where((wal) => wal.storageOwner == owner).map((wal) => wal.toJson())],
    };

    final jsonString = jsonEncode(jsonData);
    final temporary = File('${_walFile!.path}.part');
    await temporary.writeAsString(jsonString, flush: true);
    await temporary.rename(_walFile!.path);

    Logger.debug('Successfully saved ${wals.length} WALs to file');
    return true;
  }

  static Future<void> _createBackup() async {
    try {
      if (_walFile != null && _walFile!.existsSync() && _walBackupFile != null) {
        await _walFile!.copy(_walBackupFile!.path);
      }
    } on FileSystemException catch (e) {
      Logger.debug('WalFileManager: Failed to create backup: $e');
    }
  }

  /// Load WALs from backup file
  static Future<List<Wal>> _loadFromBackup() async {
    if (_walBackupFile == null || !_walBackupFile!.existsSync()) {
      return [];
    }

    final content = await _walBackupFile!.readAsString();
    if (content.isEmpty) {
      return [];
    }

    dynamic jsonData;
    try {
      jsonData = jsonDecode(content);
    } on FormatException catch (e) {
      Logger.debug('WAL backup file is also corrupted ($e), returning empty list');
      return [];
    }
    if (jsonData is! Map<String, dynamic> || jsonData['wals'] is! List) {
      return [];
    }

    final walsList = jsonData['wals'] as List;
    return Wal.fromJsonList(walsList).where((wal) => wal.storageOwner == Wal.currentStorageOwner).toList();
  }

  static Future<bool> migrateFromPreferences(List<Wal> prefsWals) async {
    if (prefsWals.isEmpty) {
      Logger.debug('No WALs to migrate from preferences');
      return true;
    }

    final success = await saveWals(prefsWals);
    if (success) {
      Logger.debug('Successfully migrated ${prefsWals.length} WALs from preferences to file');
    }
    return success;
  }

  static Future<void> clearAll() async {
    await loadWals(); // A deliberate clear covers the whole stored list.
    await saveWals([]); // Other accounts keep their recordings and recovery metadata.
  }

  static final RegExp _recordingName = RegExp(
    r'^audio_([a-z0-9]+)_(?:opus|opus_fs320|pcm16|pcm8|lc3_fs1030)_\d+_\d+_fs\d+_\d{10}\.bin$',
  );

  /// Audio files on disk that no stored list mentions, ready to be listed again.
  ///
  /// A file does not say which account recorded it, so nothing is returned when
  /// this phone has known another account. Recent files are left alone: they may
  /// still be written, or be about to be listed by their writer.
  static Future<List<Wal>> findUnlistedRecordings(List<Wal> known, {DateTime? now}) async {
    if (_walFile == null || AuthService.instance.currentUser == null) return [];
    final owner = Wal.currentStorageOwner;
    final preferences = await SharedPreferences.getInstance();
    if (preferences.getKeys().any((key) => key.startsWith('ollomi.cache.') && key != 'ollomi.cache.$owner')) return [];

    final listed = <String>{
      for (final wal in known) ...[wal.getFileName() as String, if (wal.filePath != null) wal.filePath!.split('/').last],
    };
    if (await _walFile!.exists()) {
      final stored = jsonDecode(await _walFile!.readAsString()) as Map<String, dynamic>;
      for (final wal in Wal.fromJsonList(stored['wals'] as List)) {
        final signedIn = wal.storageOwner != 'unassigned' && !wal.storageOwner.endsWith('|');
        if (signedIn && wal.storageOwner != owner) return [];
        listed.add(wal.getFileName() as String);
        if (wal.filePath != null) listed.add(wal.filePath!.split('/').last);
      }
    }

    final settledBefore = (now ?? DateTime.now()).subtract(const Duration(minutes: 10));
    final found = <Wal>[];
    await for (final entity in _walFile!.parent.list()) {
      if (entity is! File) continue;
      final name = entity.path.split('/').last;
      final device = _recordingName.firstMatch(name)?.group(1);
      // Transcribe Later files have their own list, built from the directory.
      if (device == null || device.startsWith(batchRecordingDevice) || listed.contains(name)) continue;
      final info = BatchRecordingInfo.fromFileName(name);
      final stat = await entity.stat();
      if (info == null || stat.size == 0 || stat.modified.isAfter(settledBefore)) continue;
      found.add(
        Wal(
          timerStart: info.timerStart,
          codec: info.codec,
          sampleRate: info.sampleRate,
          seconds: info.estimateSeconds(stat.size),
          status: WalStatus.miss,
          storage: WalStorage.disk,
          filePath: name,
          device: device,
          storageOwner: owner,
        ),
      );
    }
    return found;
  }

  static Future<bool> ownsFiles(List<File> files) async {
    final wals = await loadWals();
    final names = wals.expand((wal) => [wal.getFileName(), wal.filePath?.split('/').last]).toSet();
    return files.every((file) => names.contains(file.path.split('/').last));
  }

  static Future<Map<String, int>> getFileInfo() async {
    int mainFileSize = 0;
    int backupFileSize = 0;

    if (_walFile != null && _walFile!.existsSync()) {
      mainFileSize = await _walFile!.length();
    }

    if (_walBackupFile != null && _walBackupFile!.existsSync()) {
      backupFileSize = await _walBackupFile!.length();
    }

    return {'mainFileSize': mainFileSize, 'backupFileSize': backupFileSize};
  }

  /// Migrate legacy Limitless pending files from SharedPreferences to the new WAL system.
  /// This handles files that were saved under the old 'flash_page_pending_uploads' key.
  /// The old implementation stored full absolute paths like '/path/to/docs/audio_limitless_...bin'
  /// Returns the number of files migrated.
  static Future<int> migrateLegacyLimitlessFiles(List<Wal> existingWals) async {
    final prefs = SharedPreferencesUtil();

    // Check if migration was already done
    if (prefs.getBool(_migrationCompletedKey)) {
      Logger.debug('WalFileManager: Legacy Limitless migration already completed');
      return 0;
    }

    // Get legacy pending files from SharedPreferences (stored as full absolute paths)
    final legacyFiles = prefs.getStringList(_legacyPendingFilesKey);
    if (legacyFiles.isEmpty) {
      Logger.debug('WalFileManager: No legacy Limitless files to migrate');
      prefs.saveBool(_migrationCompletedKey, true);
      return 0;
    }

    Logger.debug('WalFileManager: Found ${legacyFiles.length} legacy Limitless files to migrate');

    int migratedCount = 0;
    final newWals = <Wal>[];

    for (final fullPath in legacyFiles) {
      try {
        // Old implementation stored full absolute paths
        final file = File(fullPath);
        if (!file.existsSync()) {
          Logger.debug('WalFileManager: Legacy file not found, skipping: $fullPath');
          continue;
        }

        // Extract just the filename for WAL storage (consistent with new system)
        final fileName = fullPath.split('/').last;

        // Check if this file is already tracked in existing WALs
        final alreadyTracked = existingWals.any(
          (wal) =>
              wal.filePath == fullPath ||
              wal.filePath == fileName ||
              (wal.filePath != null && wal.filePath!.endsWith(fileName)),
        );

        if (alreadyTracked) {
          Logger.debug('WalFileManager: File already tracked, skipping: $fileName');
          continue;
        }

        // Parse info from filename
        // Expected format: audio_limitless_opus_16000_1_fs320_r{random}_{timestampMs}.bin
        int timerStart = DateTime.now().millisecondsSinceEpoch ~/ 1000;
        int seconds = 30; // Default estimate

        // Try to extract timestamp from filename (13-digit millisecond timestamp)
        final timestampMatch = RegExp(r'_(\d{13})\.bin$').firstMatch(fileName);
        if (timestampMatch != null) {
          timerStart = int.parse(timestampMatch.group(1)!) ~/ 1000;
        }

        // Estimate duration from file size (~8KB per second for opus)
        final fileSize = await file.length();
        seconds = (fileSize / 8000).ceil();
        if (seconds < 1) seconds = 1;

        // Create WAL entry for this file
        // Store just the filename (new system uses Wal.getFilePath() to resolve full path)
        final wal = Wal(
          timerStart: timerStart,
          codec: BleAudioCodec.opus,
          channel: 1,
          sampleRate: 16000,
          seconds: seconds,
          status: WalStatus.miss,
          storage: WalStorage.disk,
          filePath: fileName,
          device: 'limitless',
          deviceModel: 'Limitless',
          originalStorage: WalStorage.flashPage,
        );

        newWals.add(wal);
        migratedCount++;
        Logger.debug('WalFileManager: Migrated legacy file: $fileName (${seconds}s)');
      } catch (e) {
        Logger.debug('WalFileManager: Error migrating file $fullPath: $e');
      }
    }

    // Save migrated WALs
    if (newWals.isNotEmpty) {
      final allWals = List<Wal>.from(existingWals)..addAll(newWals);
      await saveWals(allWals);
      Logger.debug('WalFileManager: Saved ${newWals.length} migrated WALs');
    }

    // Clear legacy SharedPreferences and mark migration complete
    prefs.saveStringList(_legacyPendingFilesKey, []);
    prefs.saveBool(_migrationCompletedKey, true);

    Logger.debug('WalFileManager: Legacy Limitless migration complete. Migrated $migratedCount files.');
    return migratedCount;
  }

  /// Also migrate any WALs that might be in inconsistent state from old implementation.
  /// This fixes WALs that have storage=flashPage but already have a local file.
  static Future<bool> migrateInconsistentWals(List<Wal> wals) async {
    bool needsSave = false;

    for (var wal in wals) {
      // Case 1: FlashPage WAL that has a file locally - was downloaded but not transitioned
      if (wal.storage == WalStorage.flashPage && wal.filePath != null && wal.filePath!.isNotEmpty) {
        Logger.debug('WalFileManager: Fixing inconsistent WAL ${wal.id} - has file but storage=flashPage');
        wal.storage = WalStorage.disk;
        wal.originalStorage = WalStorage.flashPage;
        needsSave = true;
      }

      // Case 2: Limitless device WAL on disk without originalStorage tracking
      if (wal.storage == WalStorage.disk &&
          wal.originalStorage == null &&
          (wal.deviceModel?.toLowerCase().contains('limitless') == true ||
              wal.filePath?.contains('limitless') == true)) {
        Logger.debug('WalFileManager: Setting originalStorage=flashPage for Limitless WAL ${wal.id}');
        wal.originalStorage = WalStorage.flashPage;
        needsSave = true;
      }
    }

    if (needsSave) {
      await saveWals(wals);
      Logger.debug('WalFileManager: Saved WALs after inconsistency fixes');
    }

    return needsSave;
  }
}
