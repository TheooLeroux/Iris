import 'dart:async';
import 'dart:convert';
import 'package:flutter/services.dart';

/// Le moteur s'exécute dans l'app Android, sans transport HTTP local.
class IrisEngine {
  static const channel = MethodChannel('iris/engine');
  bool closed = false;
  void close() => closed = true;

  Future<bool> configured() async {
    final status = await channel.invokeMapMethod<String, dynamic>('settings');
    return status?['configured'] == true;
  }

  Future<void> setKey(String key) => channel.invokeMethod<void>('setKey', key);
  Future<void> clearKey() => channel.invokeMethod<void>('clearKey');

  Future<dynamic> request(
    String path, {
    Map? body,
    String? token,
    Duration responseTimeout = const Duration(seconds: 30),
  }) async {
    try {
      final raw = await channel
          .invokeMethod<String>('request', {
            'path': path,
            'body': body == null ? null : jsonEncode(body),
          })
          .timeout(responseTimeout);
      final result = jsonDecode(raw!) as Map;
      if (result['error'] != null) throw FormatException(result['error']);
      return result['data'];
    } on PlatformException catch (error) {
      throw FormatException(error.message ?? 'Action indisponible. Réessaie.');
    } on TimeoutException {
      throw const FormatException(
        'La recherche prend trop de temps. Réessaie dans un instant.',
      );
    }
  }

  Future<Map?> pendingAdvice() =>
      channel.invokeMapMethod<String, dynamic>('pendingAdvice');

  Future<Map> startAdvice(Map body) async {
    try {
      return (await channel.invokeMapMethod<String, dynamic>(
        'startAdvice',
        jsonEncode(body),
      ))!;
    } on PlatformException catch (error) {
      throw FormatException(error.message ?? 'Recherche indisponible.');
    }
  }

  Future<void> ackAdvice(String id) => channel.invokeMethod('ackAdvice', id);

  Future<Map> waitForAdvice(Map job) async {
    final id = job['id'] as String;
    while (job['status'] == 'running' && !closed) {
      await Future<void>.delayed(const Duration(seconds: 2));
      if (closed) break;
      final current = await pendingAdvice();
      if (current == null || current['id'] != id) break;
      job = current;
    }
    if (job['status'] != 'finished') {
      throw FormatException(job['error'] ?? 'Recherche interrompue.');
    }
    final run = await request('history/${Uri.encodeComponent(id)}');
    if (run is! Map || run['status'] != 'done') {
      throw FormatException(
        run is Map && run['error'] is String
            ? run['error']
            : 'Recherche interrompue. Tu peux la relancer.',
      );
    }
    return run['result'] as Map;
  }

  Future<String?> cover(List sources) async {
    for (final source in sources) {
      try {
        final result = await request(
          'cover/${Uri.encodeComponent(source['id'])}',
        );
        if (result['url'] is String) return result['url'];
      } catch (_) {
        continue;
      }
    }
    return null;
  }
}
