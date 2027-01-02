import 'dart:async';

import 'package:firebase_messaging/firebase_messaging.dart';
import 'package:material_ui/material_ui.dart';

import 'api.dart';
import 'push.dart';

const teal = Color(0xff47d7c6),
    amber = Color(0xfff4b860),
    coral = Color(0xffff857b);
const views = {
  'all': 'Señales',
  'paths': 'Spikes y trayectos',
  'shadow': 'Volatility v2 · simulación',
  'compatible': 'Compatibles',
  'volatility': 'Volatility',
  'boom_crash': 'Boom y Crash',
  'open': 'Sin cerrar',
  'journal': 'Diario',
};
const outcomes = {
  'compatible': 'Compatible al consultar',
  'incompatible': 'Incompatible con los mínimos',
  'unverifiable': 'Sin verificar',
};
const results = {
  '': 'Pendiente',
  'win': 'Ganadora',
  'loss': 'Perdedora',
  'draw': 'Empate',
};
const touches = {'': 'Pendiente', 'yes': 'Sí', 'no': 'No', 'unknown': 'No sé'};

Future<void> main() async {
  WidgetsFlutterBinding.ensureInitialized();
  final push = await Push.initialize();
  runApp(
    MaterialApp(
      title: 'RanProS Avisador',
      debugShowCheckedModeBanner: false,
      theme: ThemeData.dark().copyWith(
        colorScheme: ColorScheme.fromSeed(
          seedColor: teal,
          brightness: Brightness.dark,
          primary: teal,
          surface: const Color(0xff0d1f28),
        ),
        scaffoldBackgroundColor: const Color(0xff08141b),
        inputDecorationTheme: const InputDecorationTheme(
          border: OutlineInputBorder(),
        ),
      ),
      home: Login(push: push),
    ),
  );
}

class Login extends StatefulWidget {
  final Push? push;
  const Login({super.key, this.push});
  @override
  State<Login> createState() => _LoginState();
}

class _LoginState extends State<Login> {
  final url = TextEditingController(
    text: const String.fromEnvironment('RANPROS_URL'),
  );
  final user = TextEditingController(), password = TextEditingController();
  bool busy = false;
  String error = '';
  @override
  void dispose() {
    url.dispose();
    user.dispose();
    password.dispose();
    super.dispose();
  }

  Future<void> login() async {
    if (busy) return;
    setState(() {
      busy = true;
      error = '';
    });
    Api? api;
    try {
      final session = Api(server(url.text));
      api = session;
      await session.call('login', {
        'username': user.text.trim(),
        'password': password.text,
      });
      if (!mounted) {
        session.close();
        return;
      }
      password.clear();
      await Navigator.push(
        context,
        MaterialPageRoute(builder: (_) => Feed(session, push: widget.push)),
      );
    } on ApiError catch (e) {
      error = e.message;
    } finally {
      api?.close();
      if (mounted) setState(() => busy = false);
    }
  }

  @override
  Widget build(BuildContext context) => Scaffold(
    body: SafeArea(
      child: Center(
        child: SingleChildScrollView(
          padding: const EdgeInsets.all(24),
          child: ConstrainedBox(
            constraints: const BoxConstraints(maxWidth: 420),
            child: Column(
              crossAxisAlignment: CrossAxisAlignment.stretch,
              spacing: 18,
              children: [
                const Icon(Icons.radar, size: 58, color: teal),
                Text(
                  'RanProS · Avisador',
                  textAlign: TextAlign.center,
                  style: Theme.of(context).textTheme.headlineSmall,
                ),
                const Text(
                  'Usa solo tu panel de confianza y tus credenciales de RanProS. Nunca introduzcas el token de Deriv.',
                ),
                TextField(
                  controller: url,
                  keyboardType: TextInputType.url,
                  decoration: const InputDecoration(labelText: 'Panel HTTPS'),
                ),
                TextField(
                  controller: user,
                  autocorrect: false,
                  decoration: const InputDecoration(labelText: 'Usuario'),
                ),
                TextField(
                  controller: password,
                  obscureText: true,
                  onSubmitted: (_) => login(),
                  decoration: const InputDecoration(labelText: 'Contraseña'),
                ),
                if (error.isNotEmpty)
                  Text(error, style: const TextStyle(color: coral)),
                FilledButton(
                  onPressed: busy ? null : login,
                  child: Text(busy ? 'Conectando…' : 'Entrar'),
                ),
              ],
            ),
          ),
        ),
      ),
    ),
  );
}

class Feed extends StatefulWidget {
  final Api api;
  final Push? push;
  const Feed(this.api, {super.key, this.push});
  @override
  State<Feed> createState() => _FeedState();
}

class _FeedState extends State<Feed> {
  late final Timer timer;
  final pages = <int?>[null];
  String view = 'all', error = '';
  String symbol = '';
  List<String> symbols = const [];
  Iterable<String> get visibleSymbols => symbols.where((name) {
    final volatility = name.startsWith('Volatility ');
    if (view == 'shadow' || view == 'volatility') return volatility;
    if (view == 'boom_crash') return !volatility;
    return true;
  });
  Data? data;
  int generation = 0;
  bool loading = false, editing = false, exiting = false;
  bool configuringPush = false, openingSignal = false;
  Future<void>? pushRefresh;
  final pushListeners = <StreamSubscription<dynamic>>[];
  @override
  void initState() {
    super.initState();
    load();
    final push = widget.push;
    if (push != null) {
      pushListeners.addAll([
        FirebaseMessaging.onMessageOpenedApp.listen((message) {
          push.pending = null;
          openSignal(message.data['signal']);
        }),
        FirebaseMessaging.onMessage.listen((message) {
          final key = message.data['signal'];
          if (key is! String || !mounted || exiting) return;
          ScaffoldMessenger.of(context).showSnackBar(
            SnackBar(
              content: Text(message.notification?.title ?? 'Señal compatible'),
              action: SnackBarAction(
                label: 'Ver señal',
                onPressed: () => openSignal(key),
              ),
            ),
          );
        }),
        push.tokenUpdates.listen((token) => refreshPush(push, token)),
      ]);
      WidgetsBinding.instance.addPostFrameCallback((_) {
        if (!mounted) return;
        final signal = push.pending;
        push.pending = null;
        openSignal(signal);
        refreshPush(push);
      });
    }
    timer = Timer.periodic(const Duration(seconds: 6), (_) {
      if (!editing &&
          !loading &&
          WidgetsBinding.instance.lifecycleState == AppLifecycleState.resumed) {
        load();
      }
    });
  }

  @override
  void dispose() {
    timer.cancel();
    for (final listener in pushListeners) {
      unawaited(listener.cancel());
    }
    super.dispose();
  }

  Future<void> logout([bool expired = false]) async {
    if (exiting) return;
    exiting = true;
    timer.cancel();
    if (!expired) {
      try {
        await pushRefresh?.catchError((Object _) {});
        await widget.push?.signOut(widget.api);
      } on Exception {
        // El cierre de sesión del panel sigue disponible sin Firebase.
      }
      try {
        await widget.api.call('logout', {});
      } on ApiError {
        /* La sesión local se descarta igualmente. */
      }
    }
    if (mounted) Navigator.popUntil(context, (route) => route.isFirst);
  }

  Future<void> refreshPush(Push push, [String? token]) async {
    if (exiting || configuringPush || pushRefresh != null) return;
    try {
      final current = push.sync(widget.api, token);
      pushRefresh = current;
      await current;
    } on Exception {
      // Los ajustes de notificaciones permiten reintentar sin bloquear el diario.
    } finally {
      pushRefresh = null;
    }
  }

  Future<void> openSignal(Object? key) async {
    if (key is! String || openingSignal || exiting || !mounted) return;
    openingSignal = true;
    try {
      final query = Uri(queryParameters: {'signal': key}).query;
      final data = await widget.api.call('avisador?$query');
      if (!mounted || exiting) return;
      final row = data['item'] as Data;
      final register = await showDialog<bool>(
        context: context,
        builder: (context) => AlertDialog(
          title: const Text('Señal de Avisador'),
          content: SingleChildScrollView(
            child: SignalCard(row, () => Navigator.pop(context, true)),
          ),
          actions: [
            TextButton(
              onPressed: () => Navigator.pop(context),
              child: const Text('Cerrar'),
            ),
          ],
        ),
      );
      if (mounted && register == true) await edit(row);
    } on ApiError catch (e) {
      if (!mounted) return;
      if (e.status == 401) {
        widget.push?.pending = key;
        await logout(true);
      } else {
        ScaffoldMessenger.of(context)
            .showSnackBar(SnackBar(content: Text(e.message)));
      }
    } finally {
      openingSignal = false;
    }
  }

  Future<void> configurePush() async {
    final push = widget.push;
    if (push == null) {
      ScaffoldMessenger.of(context).showSnackBar(
        const SnackBar(
          content: Text(
            'Este APK no incluye la configuración de Firebase para Android.',
          ),
        ),
      );
      return;
    }
    if (configuringPush) return;
    setState(() => configuringPush = true);
    try {
      await pushRefresh?.catchError((Object _) {});
      final settings = await push.status(widget.api);
      if (!mounted || exiting) return;
      var enabled = settings['enabled'] == true;
      var strict = settings['confidence_only'] == true;
      final save = await showDialog<bool>(
        context: context,
        builder: (context) => StatefulBuilder(
          builder: (context, update) => AlertDialog(
            title: const Text('Notificaciones'),
            content: Column(
              mainAxisSize: MainAxisSize.min,
              children: [
                SwitchListTile(
                  title: const Text('Avisar de señales compatibles'),
                  value: enabled,
                  onChanged: (value) => update(() => enabled = value),
                ),
                SwitchListTile(
                  title: const Text('Solo MEDIUM y HIGH'),
                  value: strict,
                  onChanged: enabled
                      ? (value) => update(() => strict = value)
                      : null,
                ),
              ],
            ),
            actions: [
              TextButton(
                onPressed: () => Navigator.pop(context),
                child: const Text('Cancelar'),
              ),
              FilledButton(
                onPressed: () => Navigator.pop(context, true),
                child: const Text('Guardar'),
              ),
            ],
          ),
        ),
      );
      if (save != true || !mounted || exiting) return;
      await push.update(widget.api, enabled, strict);
      if (mounted) {
        ScaffoldMessenger.of(context).showSnackBar(
          SnackBar(
            content: Text(enabled ? 'Avisos activados' : 'Avisos silenciados'),
          ),
        );
      }
    } on Exception catch (e) {
      if (mounted) {
        ScaffoldMessenger.of(context).showSnackBar(
          SnackBar(
            content: Text(
              e is ApiError
                  ? e.message
                  : 'No se pudo configurar Firebase. Reintenta.',
            ),
          ),
        );
      }
    } finally {
      if (mounted) setState(() => configuringPush = false);
    }
  }

  Future<void> load() async {
    if (exiting) return;
    final id = ++generation;
    loading = true;
    try {
      final query = Uri(
        queryParameters: {
          'view': view,
          if (symbol.isNotEmpty) 'symbol': symbol,
          if (pages.last != null) 'before': pages.last.toString(),
        },
      ).query;
      final page = await widget.api.call('avisador?$query');
      if (mounted && id == generation) {
        setState(() {
          symbols = (page['symbols'] as List?)?.cast<String>() ?? const [];
          if (!symbols.contains(symbol)) symbol = '';
          data = page;
          error = '';
        });
      }
    } on ApiError catch (e) {
      if (!mounted || id != generation) return;
      if (e.status == 401) {
        await logout(true);
        return;
      }
      setState(() {
        error = e.message;
        data = null;
      });
    } finally {
      if (id == generation) loading = false;
    }
  }

  void change(void Function() update) {
    setState(() {
      update();
      data = null;
      error = '';
    });
    load();
  }

  void filter({String? nextView, String? nextSymbol}) {
    change(() {
      view = nextView ?? view;
      symbol = nextSymbol ?? symbol;
      if (!visibleSymbols.contains(symbol)) symbol = '';
      pages
        ..clear()
        ..add(null);
    });
  }

  Future<void> edit(Data row) async {
    editing = true;
    final change = await showDialog<Data>(
      context: context,
      builder: (_) => Editor(row),
    );
    if (!mounted) return;
    if (change != null) {
      String message = 'Guardado en el diario';
      try {
        await widget.api.call('avisador', change);
      } on ApiError catch (e) {
        if (e.status == 401) {
          await logout(true);
          return;
        }
        message = e.message;
      }
      if (!mounted) return;
      ScaffoldMessenger.of(context)
          .showSnackBar(SnackBar(content: Text(message)));
      await load();
    }
    editing = false;
  }

  @override
  Widget build(BuildContext context) {
    final rows = (data?['items'] as List?)?.cast<Data>() ?? [];
    return Scaffold(
      appBar: AppBar(
        automaticallyImplyLeading: false,
        title: const Text('Avisador'),
        actions: [
          IconButton(
            onPressed: configuringPush ? null : configurePush,
            icon: const Icon(Icons.notifications_outlined),
            tooltip: 'Notificaciones',
          ),
          IconButton(
            onPressed: load,
            icon: const Icon(Icons.refresh),
            tooltip: 'Actualizar',
          ),
          IconButton(
            onPressed: logout,
            icon: const Icon(Icons.logout),
            tooltip: 'Salir',
          ),
        ],
      ),
      body: SafeArea(
        child: Column(
          children: [
            Padding(
              padding: const EdgeInsets.all(12),
              child: Text(
                'Options demo · ${data?['account'] ?? '—'}${data?['connected'] == false ? ' · Desconectado' : ''}\nSolo registro manual. Sin órdenes a Deriv.',
              ),
            ),
            SingleChildScrollView(
              scrollDirection: Axis.horizontal,
              child: Row(
                children: [
                  for (final v in views.entries)
                    Padding(
                      padding: const EdgeInsets.symmetric(horizontal: 4),
                      child: ChoiceChip(
                        label: Text(v.value),
                        selected: view == v.key,
                        onSelected: (_) => filter(nextView: v.key),
                      ),
                    ),
                ],
              ),
            ),
            if (symbols.isNotEmpty)
              Padding(
                padding: const EdgeInsets.symmetric(
                  horizontal: 16,
                  vertical: 6,
                ),
                child: DropdownButton<String>(
                  value: symbol,
                  isExpanded: true,
                  menuMaxHeight: 420,
                  icon: const Icon(Icons.filter_list),
                  items: [
                    const DropdownMenuItem(
                      value: '',
                      child: Text('Todos los índices'),
                    ),
                    for (final name in visibleSymbols)
                      DropdownMenuItem(
                        value: name,
                        child: Text(name.replaceFirst(RegExp(r' Index$'), '')),
                      ),
                  ],
                  onChanged: (value) => filter(nextSymbol: value),
                ),
              ),
            if (error.isNotEmpty)
              Padding(
                padding: const EdgeInsets.all(16),
                child: Text(error, style: const TextStyle(color: amber)),
              )
            else if (data == null)
              const LinearProgressIndicator()
            else if (rows.isEmpty)
              const Padding(
                padding: EdgeInsets.all(24),
                child: Text('Sin registros en esta vista.'),
              ),
            Expanded(
              child: ListView.builder(
                key: ValueKey('$view-$symbol-${pages.last}'),
                padding: const EdgeInsets.all(10),
                itemCount: rows.length,
                itemBuilder: (_, i) => switch (view) {
                  'paths' => PathCard(rows[i]),
                  'shadow' => SimulationCard(rows[i]),
                  _ => SignalCard(rows[i], () => edit(rows[i])),
                },
              ),
            ),
            Row(
              mainAxisAlignment: MainAxisAlignment.spaceEvenly,
              children: [
                TextButton(
                  onPressed: pages.length > 1
                      ? () => change(pages.removeLast)
                      : null,
                  child: const Text('Más recientes'),
                ),
                TextButton(
                  onPressed: data?['next'] != null
                      ? () => change(() => pages.add(data!['next']))
                      : null,
                  child: const Text('Anteriores'),
                ),
              ],
            ),
          ],
        ),
      ),
    );
  }
}

String stamp(Data r) =>
    DateTime.fromMillisecondsSinceEpoch((r['time'] * 1000).round())
        .toLocal()
        .toString()
        .substring(0, 19);

class PathCard extends StatelessWidget {
  final Data row;
  const PathCard(this.row, {super.key});

  @override
  Widget build(BuildContext context) {
    const profiles = {
      'long': 'Largo',
      'short': 'Corto',
      'uncertain': 'Indefinido',
    };
    final scores = row['scores'] as List;
    final spike = row['spike'] as List?;
    final actual = row['actual'];
    final observed = row['spike_actual'] as List?;
    String pct(num v) => '${(100 * v).toStringAsFixed(1)}%';
    String hit(int i) => actual[i] == 1
        ? 'Sí'
        : actual[i] == 0
        ? 'No'
        : 'Ambiguo';
    String outcome(int i) => actual == null
        ? 'Pendiente'
        : actual == 'gap'
        ? 'Sin datos'
        : '${hit(i)} / ${hit(i + 1)}';
    String jump() {
      if (observed == null) return 'Pendiente';
      if (observed[0] < 0) return 'Sin ticks completos';
      if (observed[0] == 1) return 'Sí, primer minuto';
      return observed[1] == 1 ? 'Sí, minutos 2–5' : 'No';
    }

    Widget side(String key, String label, int index) => Column(
      crossAxisAlignment: CrossAxisAlignment.start,
      children: [
        Text(
          '$label · ${profiles[row[key]]}',
          style: Theme.of(context).textTheme.titleMedium,
        ),
        Text(
          '1,5 R en 5 min: ${pct(scores[index])} · 3 R en 30 min: ${pct(scores[index + 1])}',
        ),
        Text(
          'Alcanzado antes del SL: ${outcome(index)}',
          style: Theme.of(context).textTheme.bodySmall,
        ),
      ],
    );
    return Card(
      child: Padding(
        padding: const EdgeInsets.all(16),
        child: Column(
          crossAxisAlignment: CrossAxisAlignment.start,
          spacing: 10,
          children: [
            Text(
              'Simulación experimental · ${stamp(row)}',
              style: const TextStyle(color: amber),
            ),
            Text(row['symbol'], style: Theme.of(context).textTheme.titleLarge),
            Text(
              'Inicio ${stamp({'time': row['start']}).substring(11)} · 1 R = ${(row['risk'] as num).toStringAsFixed(5)} puntos',
            ),
            if (spike != null) ...[
              Text(
                'Spike ${row['up'] ? 'alcista' : 'bajista'} · 1 min ${pct(spike[0])} · 5 min ${pct(spike[1])}',
                style: const TextStyle(color: amber),
              ),
              Text(
                'Base histórica: ${pct(row['base'][0])} / ${pct(row['base'][1])}\nObservado: ${jump()}',
              ),
            ],
            side('buy', 'Compra', 0),
            side('sell', 'Venta', 2),
            Text(
              'Perfil: el mayor objetivo con al menos 50 % estimado. Sin órdenes.',
              style: Theme.of(context).textTheme.bodySmall,
            ),
          ],
        ),
      ),
    );
  }
}

class SimulationCard extends StatelessWidget {
  final Data row;
  const SimulationCard(this.row, {super.key});

  @override
  Widget build(BuildContext context) {
    const actions = {
      'BUY': 'Comprar',
      'SELL': 'Vender',
      'ABSTAIN': 'Abstenerse',
    };
    const reasons = {
      'stale': 'Vela desactualizada',
      'invalid_history': 'Historial incompleto o vela inválida',
      'neither': 'Riesgo de fallo en ambos sentidos',
      'insufficient_edge': 'Ventaja insuficiente',
      'close_scores': 'Diferencia insuficiente',
      'edge': 'Supera el filtro de simulación',
    };
    const results = {
      'sl': 'SL',
      'tp': 'TP',
      'ambiguous': 'Ambiguo',
      'timeout': 'Sin toque',
      'gap': 'Sin datos',
    };
    final scores = row['scores'] as List?;
    String pct(int i) => '${(100 * (scores![i] as num)).toStringAsFixed(1)}%';
    return Card(
      child: Padding(
        padding: const EdgeInsets.all(16),
        child: Column(
          crossAxisAlignment: CrossAxisAlignment.start,
          spacing: 8,
          children: [
            Text(
              'Simulación v2 sin validar · ${stamp(row)}',
              style: const TextStyle(color: amber),
            ),
            Text(
              '${row['symbol']} · ${actions[row['action']]}',
              style: Theme.of(context).textTheme.titleMedium,
            ),
            Text(reasons[row['reason']] ?? 'Sin evaluación'),
            if (scores != null) ...[
              Text(
                'TP antes de SL · Compra ${pct(0)} · Venta ${pct(1)}\nNinguna alcanza TP primero: ${pct(2)}',
              ),
              Text(
                row['buy'] == null
                    ? 'Pendiente · 60 M1'
                    : 'Compra: ${results[row['buy']]} · Venta: ${results[row['sell']]}',
              ),
            ],
          ],
        ),
      ),
    );
  }
}

class SignalCard extends StatelessWidget {
  final Data r;
  final VoidCallback edit;
  const SignalCard(this.r, this.edit, {super.key});
  @override
  Widget build(BuildContext context) {
    final status = r['outcome'];
    return Card(
      child: Padding(
        padding: const EdgeInsets.all(16),
        child: Column(
          crossAxisAlignment: CrossAxisAlignment.start,
          spacing: 8,
          children: [
            if (r['experiment'] != null)
              Text(
                r['experiment'] == 'volatility'
                    ? 'Experimental · modelo sin validar en Volatility'
                    : 'Experimental · sin mecha de riesgo',
                style: const TextStyle(color: amber),
              ),
            Text(
              outcomes[status] ?? 'Sin verificar',
              style: TextStyle(
                color: status == 'compatible' ? teal : amber,
                fontWeight: FontWeight.bold,
              ),
            ),
            Text(
              '${r['symbol']} · ${r['direction']}',
              style: Theme.of(context).textTheme.titleLarge,
            ),
            Text('${stamp(r)} · ${r['contract']} ×${r['multiplier']}'),
            Text(
              'Referencia ${r['reference']}   SL ${r['sl']}   TP ${r['tp']}',
            ),
            Text(
              '${r['currency']} · Stake ${r['stake']}   SL ${r['sl_amount']}   TP ${r['tp_amount']}\nMínimos: SL ${r['sl_min'] ?? '—'}   TP ${r['tp_min'] ?? '—'}',
            ),
            if (r['decision'] == 'taken')
              Text(
                'Tomada · Entrada ${r['entry'] ?? '—'} · ${results[r['result'] ?? '']} · TP: ${touches[r['touched'] ?? '']}',
              ),
            if (r['decision'] == 'skipped') const Text('No tomada'),
            OutlinedButton(
              onPressed: edit,
              child: Text(
                r['decision'] == null
                    ? 'Registrar decisión'
                    : 'Editar registro',
              ),
            ),
          ],
        ),
      ),
    );
  }
}

class Editor extends StatefulWidget {
  final Data row;
  const Editor(this.row, {super.key});
  @override
  State<Editor> createState() => _EditorState();
}

class _EditorState extends State<Editor> {
  late String decision = widget.row['decision'] ?? '',
      result = widget.row['result'] ?? '',
      tp = widget.row['touched'] ?? '';
  late final entry = TextEditingController(
    text: widget.row['entry']?.toString() ?? '',
  );
  bool invalid = false;
  @override
  void dispose() {
    entry.dispose();
    super.dispose();
  }

  Widget choice(
    String label,
    Map<String, String> options,
    String value,
    ValueChanged<String> update,
  ) => DropdownButtonFormField<String>(
    initialValue: value,
    decoration: InputDecoration(labelText: label),
    items: [
      for (final o in options.entries)
        DropdownMenuItem(value: o.key, child: Text(o.value)),
    ],
    onChanged: (v) => setState(() => update(v!)),
  );
  void save() {
    final taken = decision == 'taken';
    final raw = entry.text.trim().replaceAll(',', '.');
    final price = double.tryParse(raw);
    if (taken &&
        raw.isNotEmpty &&
        (price == null || !price.isFinite || price <= 0)) {
      setState(() => invalid = true);
      return;
    }
    Navigator.pop(context, <String, dynamic>{
      'key': widget.row['key'],
      'revision': widget.row['revision'],
      'decision': decision,
      'entry': taken ? price : null,
      'result': taken && result.isNotEmpty ? result : null,
      'touched': taken && tp.isNotEmpty ? tp : null,
    });
  }

  @override
  Widget build(BuildContext context) => AlertDialog(
    scrollable: true,
    title: Text(widget.row['symbol']),
    content: Column(
      mainAxisSize: MainAxisSize.min,
      spacing: 16,
      children: [
        Text('${stamp(widget.row)} · ${outcomes[widget.row['outcome']]}'),
        choice(
          'Decisión',
          {'': 'Seleccionar', 'taken': 'Tomada', 'skipped': 'No tomada'},
          decision,
          (v) => decision = v,
        ),
        if (decision == 'skipped' && widget.row['decision'] == 'taken')
          const Text('Al guardar se borrarán la entrada y el resultado.'),
        if (decision == 'taken') ...[
          TextField(
            controller: entry,
            keyboardType: const TextInputType.numberWithOptions(decimal: true),
            decoration: InputDecoration(
              labelText: 'Entrada real (opcional)',
              errorText: invalid ? 'Introduce un precio positivo' : null,
            ),
          ),
          choice('Resultado', results, result, (v) => result = v),
          choice('¿Tocó el TP?', touches, tp, (v) => tp = v),
        ],
      ],
    ),
    actions: [
      TextButton(
        onPressed: () => Navigator.pop(context),
        child: const Text('Cancelar'),
      ),
      FilledButton(
        onPressed: decision.isEmpty ? null : save,
        child: const Text('Guardar'),
      ),
    ],
  );
}
