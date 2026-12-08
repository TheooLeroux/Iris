import 'package:flutter/material.dart';
import 'package:flutter/services.dart';
import 'advice.dart';
import 'library.dart';
import 'history.dart';
import 'reading_links.dart';
import 'engine.dart';
import 'sync.dart';
import 'settings.dart';
import 'mangatime.dart';
import 'updates.dart';
import 'recommendation_title.dart';

void main() => runApp(const ReadingApp());

class ReadingApp extends StatelessWidget {
  const ReadingApp({super.key});
  @override
  Widget build(BuildContext context) => MaterialApp(
    title: 'Iris',
    debugShowCheckedModeBanner: false,
    theme: ThemeData(
      colorScheme: ColorScheme.fromSeed(
        seedColor: const Color(0xff8d392c),
        primary: const Color(0xff8d392c),
      ),
      scaffoldBackgroundColor: const Color(0xfffaf8f2),
    ),
    home: const Notebook(),
  );
}

class Notebook extends StatefulWidget {
  const Notebook({super.key});
  @override
  State<Notebook> createState() => _NotebookState();
}

class _NotebookState extends State<Notebook> with WidgetsBindingObserver {
  int selected = 0;
  final sync = MangaSync();
  final server = IrisEngine();
  bool loading = false;
  int historyRevision = 0;
  @override
  void initState() {
    super.initState();
    sync.addListener(changed);
    sync.start();
    WidgetsBinding.instance.addObserver(this);
    WidgetsBinding.instance.addPostFrameCallback((_) {
      if (mounted) restoreAdvice();
    });
  }

  @override
  void didChangeAppLifecycleState(AppLifecycleState state) {
    if (state == AppLifecycleState.resumed && mounted && !loading) {
      IrisUpdates.check(context, automatic: true);
    }
  }

  void changed() {
    if (mounted) setState(() {});
  }

  @override
  void dispose() {
    sync.dispose();
    WidgetsBinding.instance.removeObserver(this);
    server.close();
    super.dispose();
  }

  Future<void> restoreAdvice() async {
    Map? job;
    try {
      job = await server.pendingAdvice();
    } on MissingPluginException {
      // Les autres cibles Flutter ne disposent pas du service Android.
    }
    if (!mounted || loading) return;
    if (job == null) {
      IrisUpdates.check(context, automatic: true);
      return;
    }
    await trackAdvice(() async => job);
  }

  Future<void> preview(Map<String, dynamic> request) => trackAdvice(() async {
    var job = await server.startAdvice(request);
    if (job['status'] == 'needs_key' && mounted) {
      await settings();
      if (!mounted || !await server.configured()) return null;
      job = await server.startAdvice(request);
    }
    return job;
  });

  Future<void> trackAdvice(Future<Map?> Function() getJob) async {
    if (loading) return;
    FocusManager.instance.primaryFocus?.unfocus();
    setState(() => loading = true);
    String? id;
    try {
      final job = await getJob();
      if (!mounted || job == null) return;
      id = job['id'] as String?;
      final result = await server.waitForAdvice(job);
      if (mounted) await showAdvice(result);
    } catch (e) {
      if (mounted) {
        ScaffoldMessenger.of(context).showSnackBar(
          SnackBar(
            content: Text(
              e is FormatException
                  ? e.message
                  : 'Recherche indisponible. Réessaie depuis Iris.',
            ),
          ),
        );
      }
    } finally {
      if (mounted && id != null) await server.ackAdvice(id);
      if (mounted) {
        setState(() {
          loading = false;
          historyRevision++;
        });
      }
    }
  }

  Future<void> settings() => Navigator.of(
    context,
  ).push<void>(MaterialPageRoute(builder: (_) => SettingsPage(server)));

  Widget mangaTimeAction(Map work) => MangaTimeButton(
    engine: server,
    work: work,
    onChanged: () => sync.refresh(),
  );

  Future<void> showAdvice(Map result) => showModalBottomSheet<void>(
    context: context,
    showDragHandle: true,
    isScrollControlled: true,
    builder: (context) => SafeArea(
      child: FractionallySizedBox(
        heightFactor: .8,
        child: ScaffoldMessenger(
          child: Scaffold(
            backgroundColor: Colors.transparent,
            body: ListView(
              padding: const EdgeInsets.all(20),
              children: [
                heading('Conseil de lecture'),
                Text(result['message'] ?? ''),
                for (final r in result['reservations'] ?? []) Text(r),
                for (final rec
                    in result['recommendations'] ??
                        (result['work'] == null ? [] : [result])) ...[
                  const Divider(),
                  RecommendationTitle(rec['work']['title'] as String),
                  FutureBuilder<String?>(
                    future: server.cover(rec['work']['sources'] ?? []),
                    builder: (context, s) => s.data == null
                        ? const SizedBox.shrink()
                        : Align(
                            alignment: Alignment.centerLeft,
                            child: Image.network(
                              s.data!,
                              height: 145,
                              errorBuilder: (_, e, st) =>
                                  const SizedBox.shrink(),
                            ),
                          ),
                  ),
                  if (rec['fit'] == 'exploratory')
                    Text('Piste exploratoire · ${rec['exploration_reason']}'),
                  Text(rec['why_this'] ?? ''),
                  RecommendationRatings(rec['work'] as Map),
                  for (final note in rec['reservations'] ?? []) Text(note),
                  mangaTimeAction(rec['work'] as Map),
                ],
              ],
            ),
          ),
        ),
      ),
    ),
  );
  @override
  Widget build(BuildContext context) => Scaffold(
    appBar: AppBar(
      actions: [
        IconButton(
          tooltip: 'Réglages',
          onPressed: settings,
          icon: const Icon(Icons.tune),
        ),
      ],
      title: Row(
        children: [
          Image.asset(
            'assets/iris-logo.png',
            width: 34,
            height: 34,
            excludeFromSemantics: true,
          ),
          const SizedBox(width: 8),
          const Text('Iris', style: TextStyle(fontFamily: 'serif')),
        ],
      ),
    ),
    body: SafeArea(
      top: false,
      child: IndexedStack(
        index: selected,
        children: [
          AdvicePage(loading: loading, onSearch: preview),
          HistoryPage(
            active: selected == 1,
            revision: historyRevision,
            load: () async => await server.request('history/index') as List,
            loadDetail: (id) async =>
                await server.request('history/${Uri.encodeComponent(id)}')
                    as Map,
            cover: server.cover,
            recommendationActions: mangaTimeAction,
          ),
          ReadingLinksPage(
            server,
            active: selected == 2,
            revision: historyRevision,
            library: sync.rows,
          ),
          LibraryPage(sync),
        ],
      ),
    ),
    bottomNavigationBar: NavigationBar(
      selectedIndex: selected,
      onDestinationSelected: (i) {
        FocusManager.instance.primaryFocus?.unfocus();
        setState(() => selected = i);
      },
      destinations: const [
        NavigationDestination(icon: Icon(Icons.menu_book), label: 'Conseil'),
        NavigationDestination(icon: Icon(Icons.history), label: 'Historique'),
        NavigationDestination(
          icon: Icon(Icons.travel_explore),
          label: 'Où lire',
        ),
        NavigationDestination(
          icon: Icon(Icons.library_books_outlined),
          label: 'Bibliothèque',
        ),
      ],
    ),
  );
}

Widget heading(String text) => Text(
  text,
  style: const TextStyle(fontFamily: 'serif', fontSize: 28, height: 1.15),
);
