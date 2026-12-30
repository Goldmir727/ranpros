import 'dart:io';
import 'dart:math';

import 'package:firebase_core/firebase_core.dart';
import 'package:firebase_messaging/firebase_messaging.dart';
import 'package:shared_preferences/shared_preferences.dart';

import 'api.dart';

class Push {
  final FirebaseMessaging messaging;
  final SharedPreferencesAsync prefs;
  final String installation;
  String? pending;

  Push(this.messaging, this.prefs, this.installation);

  static Future<Push?> initialize() async {
    if (!Platform.isAndroid) return null;
    try {
      await Firebase.initializeApp();
      final prefs = SharedPreferencesAsync();
      var id = await prefs.getString('push.installation');
      if (id == null) {
        final random = Random.secure();
        id = List.generate(
          16,
          (_) => random.nextInt(256),
        ).map((byte) => byte.toRadixString(16).padLeft(2, '0')).join();
        await prefs.setString('push.installation', id);
      }
      final push = Push(FirebaseMessaging.instance, prefs, id);
      push.pending = (await push.messaging.getInitialMessage())?.data['signal'];
      FirebaseMessaging.onMessageOpenedApp.listen((message) {
        push.pending = message.data['signal'];
      });
      return push;
    } on Exception {
      return null;
    }
  }

  String _preference(Api api) => 'push.enabled.${api.base.origin}';

  // El backend HTTP v1 envía a tokens de registro, no a Firebase Installation IDs.
  // ignore: deprecated_member_use
  Stream<String> get tokenUpdates => messaging.onTokenRefresh;

  Future<Data> status(Api api) =>
      api.call('avisador/push', {'installation': installation});

  Future<void> update(Api api, bool enabled, bool confidenceOnly) async {
    String? token;
    if (enabled) {
      final permission = await messaging.requestPermission();
      if (permission.authorizationStatus != AuthorizationStatus.authorized) {
        throw ApiError(
          0,
          'Permite las notificaciones de RanProS en los ajustes de Android.',
        );
      }
      // ignore: deprecated_member_use
      token = await messaging.getToken();
      if (token == null) {
        throw ApiError(0, 'No se pudo registrar el dispositivo en Firebase.');
      }
    }
    await _send(api, token, confidenceOnly);
    final pref = _preference(api);
    if (enabled) {
      await prefs.setBool(pref, confidenceOnly);
    } else {
      await prefs.remove(pref);
    }
  }

  Future<void> sync(Api api, [String? newToken]) async {
    final confidenceOnly = await prefs.getBool(_preference(api));
    if (confidenceOnly == null) return;
    final permission = await messaging.getNotificationSettings();
    if (permission.authorizationStatus != AuthorizationStatus.authorized) {
      return;
    }
    // ignore: deprecated_member_use
    final token = newToken ?? await messaging.getToken();
    if (token != null &&
        await prefs.getBool(_preference(api)) == confidenceOnly) {
      await _send(api, token, confidenceOnly);
    }
  }

  Future<void> signOut(Api api) async {
    final key = _preference(api);
    if (await prefs.getBool(key) == null) return;
    await prefs.remove(key);
    try {
      await _send(api, null, false);
    } on ApiError {
      // Invalida el token si el servidor no pudo quitar esta suscripción.
      // ignore: deprecated_member_use
      await messaging.deleteToken().timeout(const Duration(seconds: 5));
    }
  }

  Future<void> _send(Api api, String? token, bool confidenceOnly) =>
      api.call('avisador/push', {
        'installation': installation,
        'enabled': token != null,
        'confidence_only': confidenceOnly,
        'token': token,
      });
}
