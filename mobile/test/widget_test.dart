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
      if (call.method == 'pendingAdvice') return null;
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
  for (final restore in [false, true]) {
    testWidgets(
      restore
          ? 'Rouvre le conseil en cours après recréation de l’écran'
          : 'Retrouve le conseil après un passage en arrière-plan',
      (tester) async {
        final messenger =
            TestDefaultBinaryMessengerBinding.instance.defaultBinaryMessenger;
        var started = restore;
        var finished = false;
        var launches = 0;
        var acknowledgements = 0;
        messenger.setMockMethodCallHandler(const MethodChannel('iris/engine'), (
          call,
        ) async {
          final job = {
            'id': 'conseil',
            'status': finished ? 'finished' : 'running',
          };
          switch (call.method) {
            case 'pendingAdvice':
              return started ? job : null;
            case 'startAdvice':
              started = true;
              launches++;
              return job;
            case 'ackAdvice':
              acknowledgements++;
              return null;
            case 'request':
              return jsonEncode({
                'data': call.arguments['path'] == 'history/conseil'
                    ? {
                        'status': 'done',
                        'result': {
                          'message': 'Test terminé',
                          'recommendations': [],
                        },
                      }
                    : [],
              });
          }
          return null;
        });
        await tester.pumpWidget(const ReadingApp());
        await tester.pump();
        if (!restore) {
          final button = find.text('Trouver ma lecture');
          await tester.ensureVisible(button);
          await tester.tap(button);
          await tester.pump();
        }
        expect(find.text('Recherche en cours…'), findsOneWidget);
        final lifecycle = tester.binding.handleAppLifecycleStateChanged;
        lifecycle(AppLifecycleState.inactive);
        lifecycle(AppLifecycleState.hidden);
        lifecycle(AppLifecycleState.paused);
        finished = true;
        lifecycle(AppLifecycleState.hidden);
        lifecycle(AppLifecycleState.inactive);
        lifecycle(AppLifecycleState.resumed);
        await tester.pump(const Duration(seconds: 2));
        await tester.pump(const Duration(milliseconds: 400));
        expect(find.text('Test terminé'), findsOneWidget);
        expect(launches, restore ? 0 : 1);
        Navigator.of(tester.element(find.text('Test terminé'))).pop();
        await tester.pumpAndSettle();
        expect(acknowledgements, 1);
      },
    );
  }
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
