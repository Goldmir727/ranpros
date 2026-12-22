# RanProS · Avisador

Cliente Android e iOS del [panel de Options demo](../ranpros_linux/README_COOLIFY.md).
Usa el dominio HTTPS del panel sin ruta y las credenciales de RanProS.
La sesión queda en memoria. El token Deriv permanece en el servidor.

Con Flutter 3.50 y Dart 3.14:

```sh
flutter pub get
flutter analyze
flutter test
flutter build apk --debug
```

El APK de prueba queda en `build/app/outputs/flutter-apk/app-debug.apk`.
Puedes rellenar el dominio al compilar con `--dart-define=RANPROS_URL=https://tu-panel`.
La plantilla Android usa firma de depuración: configura una clave propia antes
de distribuir en una tienda. Para iOS se requiere macOS, Xcode y firma de Apple.

En primer plano la lista se actualiza cada seis segundos. Si otro cliente
guarda primero, vuelve a abrir la señal y revisa los datos. Prueba con una
observación sin registrar: marca «No tomada», abre «Diario» en la web y
comprueba la misma hora y símbolo. Solo registra operaciones que hayas
realizado tú. No se envían órdenes ni notificaciones push.
