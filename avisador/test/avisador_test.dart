import 'dart:async';
import 'dart:convert';
import 'dart:io';

import 'package:avisador/api.dart';
import 'package:avisador/main.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:material_ui/material_ui.dart';

class LoopbackHttpOverrides extends HttpOverrides {}

class FakeApi extends Api {
  FakeApi() : super(server('https://example.org'));
  final row = <String, dynamic>{
    'symbol': 'Crash 500 Index',
    'time': 1700000000.0,
    'outcome': 'incompatible',
    'key': ['demo', 'sha', 'Crash 500 Index', 120],
    'revision': 0,
    'direction': 'BUY',
    'contract': 'MULTUP',
    'multiplier': 100,
    'stake': 50,
    'reference': 3000,
    'sl': 2995,
    'tp': 3007.5,
    'currency': 'USD',
  };
  @override
  Future<Data> call(String path, [Data? body]) async {
    if (body != null) {
      expect(path, 'avisador');
      row.addAll(body);
    }
    return {
      'items': [row],
      'account': 'demo',
      'connected': true,
    };
  }
}

class FilterApi extends Api {
  FilterApi() : super(server('https://example.org'));
  late Map<String, String> query;
  @override
  Future<Data> call(String path, [Data? body]) async {
    query = Uri.parse(path).queryParameters;
    return {
      'symbols': [
        'Volatility 100 Index',
        'Volatility 100 (1s) Index',
        'Crash 500 Index',
      ],
      'items': [],
      'next': query.containsKey('before') ? null : 70,
    };
  }
}

void main() {
  testWidgets('trayectos en ambos sentidos y spike por ticks, sin órdenes', (
    tester,
  ) async {
    await tester.pumpWidget(
      const MaterialApp(
        home: Scaffold(
          body: SingleChildScrollView(
            child: PathCard({
              'symbol': 'Crash 500 Index',
              'time': 1700000000,
              'start': 1700000060,
              'up': false,
              'risk': 1,
              'scores': [.72, .52, .3, .22],
              'spike': [.1, .45],
              'base': [.11, .43],
              'spike_actual': [0, 1],
              'actual': [1, 0, -1, 0],
              'buy': 'long',
              'sell': 'uncertain',
            }),
          ),
        ),
      ),
    );
    expect(find.textContaining('Spike bajista'), findsOneWidget);
    expect(find.textContaining('minutos 2–5'), findsOneWidget);
    expect(find.textContaining('Compra · Largo'), findsOneWidget);
    expect(find.textContaining('Venta · Indefinido'), findsOneWidget);
    expect(find.textContaining('Ambiguo'), findsOneWidget);
    expect(find.byType(OutlinedButton), findsNothing);
  });

  testWidgets('filtra por índice, conserva el filtro y reinicia la página', (
    tester,
  ) async {
    final api = FilterApi();
    addTearDown(api.close);
    await tester.pumpWidget(MaterialApp(home: Feed(api)));
    await tester.pumpAndSettle();
    Future<void> tap(String text) async {
      final target = find.text(text).last;
      await tester.ensureVisible(target);
      await tester.tap(target);
      await tester.pumpAndSettle();
    }

    await tap('Anteriores');
    expect(api.query['before'], '70');
    await tap('Todos los índices');
    await tap('Volatility 100');
    expect(api.query, {'view': 'all', 'symbol': 'Volatility 100 Index'});
    await tap('Volatility v2 · simulación');
    await tap('Anteriores');
    expect(api.query, {
      'view': 'shadow',
      'symbol': 'Volatility 100 Index',
      'before': '70',
    });
    await tap('Volatility 100');
    await tap('Volatility 100 (1s)');
    expect(api.query, {
      'view': 'shadow',
      'symbol': 'Volatility 100 (1s) Index',
    });
    await tap('Boom y Crash');
    expect(api.query, {'view': 'boom_crash'});
    await tester.pumpWidget(const SizedBox());
  });

  testWidgets('la simulación v2 no permite registrar ni ejecutar', (
    tester,
  ) async {
    await tester.pumpWidget(
      const MaterialApp(
        home: Scaffold(
          body: SimulationCard({
            'symbol': 'Volatility 50 Index',
            'time': 1700000000,
            'action': 'ABSTAIN',
            'scores': [.35, .34, .31],
            'reason': 'neither',
            'buy': 'ambiguous',
            'sell': 'sl',
          }),
        ),
      ),
    );
    expect(find.textContaining('Abstenerse'), findsOneWidget);
    expect(find.textContaining('Ambiguo'), findsOneWidget);
    expect(find.textContaining('35.0%'), findsOneWidget);
    expect(find.byType(OutlinedButton), findsNothing);
  });

  test('envía JSON con longitud en bytes y conserva la sesión', () async {
    final local = await HttpServer.bind(InternetAddress.loopbackIPv4, 0);
    final requests = StreamIterator(local);
    final api = HttpOverrides.runWithHttpOverrides(
      () => Api(Uri.parse('http://127.0.0.1:${local.port}')),
      LoopbackHttpOverrides(),
    );
    addTearDown(() async {
      api.close();
      await requests.cancel();
      await local.close(force: true);
    });

    final credentials = {'username': 'demo', 'password': 'señal🔑'};
    for (final (path, payload) in [
      ('login', credentials),
      ('avisador', {'decision': 'skipped'}),
    ]) {
      final response = api.call(path, payload);
      expect(
        await requests.moveNext().timeout(const Duration(seconds: 5)),
        isTrue,
      );
      final received = requests.current;
      final bytes = await received.expand((chunk) => chunk).toList();
      expect(received.contentLength, bytes.length);
      expect(jsonDecode(utf8.decode(bytes)), payload);
      expect(received.headers.value('x-requested-with'), 'ranpros-dashboard');
      if (path == 'login') {
        received.response.cookies.add(
          Cookie('ranpros_session', 'test-session'),
        );
      } else {
        expect(received.cookies.single.value, 'test-session');
      }
      received.response.write('{"ok":true}');
      await received.response.close();
      expect(await response, {'ok': true});
    }
  });

  test('solo origen HTTPS', () {
    for (final url in [
      'http://example.org',
      'https://user:pass@example.org',
      'https://example.org/foo',
    ]) {
      expect(() => server(url), throwsA(isA<ApiError>()));
    }
  });
  testWidgets('decisión y TP independientes', (tester) async {
    final api = FakeApi();
    addTearDown(api.close);
    await tester.pumpWidget(MaterialApp(home: Feed(api)));
    await tester.pumpAndSettle();
    expect(find.text('Incompatible con los mínimos'), findsOneWidget);
    Future<void> tap(String text) async {
      final target = find.text(text).last;
      await tester.ensureVisible(target);
      await tester.tap(target);
      await tester.pumpAndSettle();
    }

    await tap('Registrar decisión');
    await tap('Seleccionar');
    await tap('Tomada');
    await tester.enterText(find.byType(TextField), '3001,5');
    for (final pair in [(1, 'Ganadora'), (2, 'No')]) {
      final target = find.byType(DropdownButtonFormField<String>).at(pair.$1);
      await tester.ensureVisible(target);
      await tester.tap(target);
      await tester.pumpAndSettle();
      await tap(pair.$2);
    }
    await tap('Guardar');
    expect(api.row['result'], 'win');
    expect(api.row['touched'], 'no');
    expect(api.row['entry'], 3001.5);
    await tester.pumpWidget(const SizedBox());
  });
}
