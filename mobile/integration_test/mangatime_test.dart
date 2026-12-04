import 'package:entre_les_lignes/engine.dart';
import 'package:flutter/material.dart';
import 'package:entre_les_lignes/main.dart';
import 'package:entre_les_lignes/mangatime.dart';
import 'package:entre_les_lignes/settings.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:integration_test/integration_test.dart';

void main() {
  IntegrationTestWidgetsFlutterBinding.ensureInitialized();
  testWidgets('Bouton historique et session via le moteur Android', (
    tester,
  ) async {
    final engine = IrisEngine();
    final connected = await MangaTimeSession.configured();
    expect(connected, isA<bool>());
    final state = await engine.request(
      'mangatime/state',
      body: {
        'work': {'title': 'Test Android sans ajout'},
      },
    );
    expect(state['added'], false);
    final library = await engine.request('mangatime/library') as List;
    expect(library, isEmpty);
    if (!connected) {
      await expectLater(
        engine.request(
          'mangatime/search',
          body: {
            'work': {'title': 'Bloom Into You'},
          },
        ),
        throwsA(
          isA<FormatException>().having(
            (e) => e.message,
            'session',
            contains('Session MangaTime'),
          ),
        ),
      );
    }

    await tester.pumpWidget(
      MaterialApp(
        home: Scaffold(
          body: MangaTimeButton(
            engine: engine,
            work: const {'title': 'Série de test'},
            onChanged: () async {},
          ),
        ),
      ),
    );
    await tester.pumpAndSettle();
    expect(find.text('Ajouter à mes à lire MangaTime'), findsOneWidget);
    await tester.pumpWidget(const ReadingApp());
    await tester.pumpAndSettle();
    await tester.tap(find.byTooltip('Réglages'));
    await tester.pumpAndSettle();
    final sessionButton = find.text(
      connected
          ? 'Remplacer la session MangaTime'
          : 'Importer la session MangaTime',
    );
    await tester.scrollUntilVisible(
      sessionButton,
      160,
      scrollable: find
          .descendant(
            of: find.byType(SettingsPage),
            matching: find.byType(Scrollable),
          )
          .first,
    );
    await tester.pumpAndSettle();
    expect(sessionButton, findsOneWidget);
    expect(tester.takeException(), isNull);
  });
}
