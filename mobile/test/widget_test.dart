import 'dart:convert';
import 'package:flutter/services.dart';
import 'package:entre_les_lignes/main.dart';
import 'package:flutter/material.dart';
import 'package:flutter_test/flutter_test.dart';

void main() {
  TestWidgetsFlutterBinding.ensureInitialized();
  setUp(() {
    final library = List.generate(
      152,
      (i) => {
        'titre': 'Lecture ${i + 1}',
        'statut': i < 25 ? 'À lire' : 'Terminé',
      },
    );
    final messenger =
        TestDefaultBinaryMessengerBinding.instance.defaultBinaryMessenger;
    messenger.setMockMethodCallHandler(
      const MethodChannel('iris/library'),
      (_) async => {
        'data': jsonEncode(library),
        'file': 'mangatime-test.json',
        'checked': 1,
      },
    );
    messenger.setMockMethodCallHandler(const MethodChannel('iris/engine'), (
      call,
    ) async {
      if (call.method == 'request') {
        final path = (call.arguments as Map)['path'];
        return jsonEncode({'data': path == 'history/index' ? [] : library});
      }
      return {'configured': false};
    });
  });
  tearDown(() {
    final messenger =
        TestDefaultBinaryMessengerBinding.instance.defaultBinaryMessenger;
    messenger.setMockMethodCallHandler(
      const MethodChannel('iris/library'),
      null,
    );
    messenger.setMockMethodCallHandler(
      const MethodChannel('iris/engine'),
      null,
    );
  });
  testWidgets(
    'Un dossier indisponible permet un conseil avec le dernier export valide',
    (tester) async {
      final messenger =
          TestDefaultBinaryMessengerBinding.instance.defaultBinaryMessenger;
      messenger.setMockMethodCallHandler(
        const MethodChannel('iris/library'),
        (_) async => {
          'data': '[]',
          'checked': 1,
          'file': 'mangatime-20261204-090000-test.json',
          'error': 'Dossier indisponible.',
        },
      );
      bool advised = false;
      messenger.setMockMethodCallHandler(const MethodChannel('iris/engine'), (
        call,
      ) async {
        if (call.method == 'settings') return {'configured': true};
        final path = (call.arguments as Map)['path'];
        if (path == 'advise') {
          advised = true;
          return jsonEncode({
            'data': {
              'status': 'done',
              'result': {'message': 'Test terminé', 'recommendations': []},
            },
          });
        }
        return jsonEncode({'data': []});
      });
      await tester.pumpWidget(const ReadingApp());
      await tester.pumpAndSettle();
      final button = find.text('Trouver ma lecture');
      await tester.ensureVisible(button);
      await tester.tap(button);
      await tester.pump();
      await tester.pump(const Duration(milliseconds: 400));
      expect(advised, isTrue);
      expect(find.text('Test terminé'), findsOneWidget);
      Navigator.of(tester.element(find.text('Test terminé'))).pop();
      await tester.pumpAndSettle();
    },
  );
  testWidgets('Conseil compact, historique et bibliothèque MangaTime', (
    tester,
  ) async {
    await tester.pumpWidget(const ReadingApp());
    await tester.pumpAndSettle();
    expect(find.text('Ma pile À lire'), findsNothing);
    expect(find.text('À quoi ressemble un conseil ?'), findsNothing);
    await tester.tap(find.text('Historique').last);
    await tester.pumpAndSettle();
    expect(find.text('Exemples enregistrés'), findsNothing);
    expect(find.text('Une demande ou un titre…'), findsOneWidget);
    await tester.tap(find.byType(NavigationDestination).last);
    await tester.pumpAndSettle();
    expect(find.text('152 titre(s)'), findsOneWidget);
    await tester.tap(find.byType(FilterChip));
    await tester.pumpAndSettle();
    expect(find.text('25 titre(s)'), findsOneWidget);
  });
}
