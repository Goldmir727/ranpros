import 'dart:async';

import 'package:material_ui/material_ui.dart';

import 'api.dart';

const teal = Color(0xff47d7c6),
    amber = Color(0xfff4b860),
    coral = Color(0xffff857b);
const views = {
  'all': 'Señales',
  'compatible': 'Compatibles',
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

void main() => runApp(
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
    home: const Login(),
  ),
);

class Login extends StatefulWidget {
  const Login({super.key});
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
        MaterialPageRoute(builder: (_) => Feed(session)),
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
  const Feed(this.api, {super.key});
  @override
  State<Feed> createState() => _FeedState();
}

class _FeedState extends State<Feed> {
  late final Timer timer;
  final pages = <int?>[null];
  String view = 'all', error = '';
  Data? data;
  int generation = 0;
  bool loading = false, editing = false, exiting = false;
  @override
  void initState() {
    super.initState();
    load();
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
    super.dispose();
  }

  Future<void> logout([bool expired = false]) async {
    if (exiting) return;
    exiting = true;
    timer.cancel();
    if (!expired) {
      try {
        await widget.api.call('logout', {});
      } on ApiError {
        /* La sesión local se descarta igualmente. */
      }
    }
    if (mounted) Navigator.popUntil(context, (route) => route.isFirst);
  }

  Future<void> load() async {
    if (exiting) return;
    final id = ++generation;
    loading = true;
    try {
      final page = await widget.api.call(
        'avisador?view=$view${pages.last == null ? '' : '&before=${pages.last}'}',
      );
      if (mounted && id == generation) {
        setState(() {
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
                        onSelected: (_) => change(() {
                          view = v.key;
                          pages
                            ..clear()
                            ..add(null);
                        }),
                      ),
                    ),
                ],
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
                key: ValueKey('$view-${pages.last}'),
                padding: const EdgeInsets.all(10),
                itemCount: rows.length,
                itemBuilder: (_, i) => SignalCard(rows[i], () => edit(rows[i])),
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
