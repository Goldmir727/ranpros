import 'dart:convert';
import 'dart:io';

typedef Data = Map<String, dynamic>;

class ApiError implements Exception {
  final int status;
  final String message;
  ApiError(this.status, this.message);
}

Uri server(String text) {
  final u = Uri.tryParse(text.trim());
  if (u == null ||
      u.scheme != 'https' ||
      u.host.isEmpty ||
      u.userInfo.isNotEmpty ||
      u.hasQuery ||
      u.hasFragment ||
      (u.path != '' && u.path != '/')) {
    throw ApiError(0, 'Introduce la dirección HTTPS del panel, sin rutas.');
  }
  return u;
}

class Api {
  final Uri base;
  final _client = HttpClient()..connectionTimeout = const Duration(seconds: 10);
  Cookie? _session;
  Api(this.base);

  Future<Data> call(String path, [Data? body]) async {
    try {
      return await _send(path, body).timeout(const Duration(seconds: 15));
    } on ApiError {
      rethrow;
    } catch (_) {
      throw ApiError(
        0,
        'Sin respuesta válida del panel. Comprueba la conexión y la URL.',
      );
    }
  }

  Future<Data> _send(String path, Data? body) async {
    final url = base.resolve('/api/$path');
    final req = await _client.openUrl(body == null ? 'GET' : 'POST', url);
    req.followRedirects = false;
    if (_session != null) req.cookies.add(_session!);
    if (body != null) {
      final bytes = utf8.encode(jsonEncode(body));
      req.headers.contentType = ContentType.json;
      req.headers.set('X-Requested-With', 'ranpros-dashboard');
      req.contentLength = bytes.length;
      req.add(bytes);
    }
    final response = await req.close();
    final data =
        jsonDecode(await response.transform(utf8.decoder).join()) as Data;
    if (response.statusCode != 200 || data['ok'] != true) {
      throw ApiError(response.statusCode, data['error'] ?? 'Error del panel');
    }
    if (path == 'login') {
      _session = response.cookies.firstWhere(
        (c) => c.name == 'ranpros_session',
      );
    }
    return data;
  }

  void close() {
    _session = null;
    _client.close(force: true);
  }
}
