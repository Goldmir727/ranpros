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
realizado tú. No se envían órdenes.

Desde la versión 0.3.1, toca **Todos los índices** y elige, por ejemplo,
**Volatility 100**. **Volatility 100 (1s)** es una opción independiente.
Cambiar de índice muestra primero sus registros más recientes. El filtro
se conserva al paginar y al cambiar entre vistas compatibles, incluida la
simulación v2. Requiere el servidor actualizado y no afecta a los avisos push.

### Spikes y trayectos

Desde 0.4.0, selecciona **Spikes y trayectos** y el índice. Por ejemplo,
para Crash 500 se muestra la probabilidad experimental de un salto bajista
en uno y cinco minutos frente a la frecuencia histórica. En los 17 índices
se comparan compra y venta con dos objetivos antes del stop: 1,5 R en 5 min
y 3 R en 30 min. El mayor objetivo con al menos un 50 % estimado determina
el perfil. Se usa una apertura teórica un minuto después del cierre analizado.
El perfil no indica cuánto tiempo mantener una operación. Consulta la
[metodología](../ranpros_linux/README_COOLIFY.md) antes de interpretar las cifras.
No se envían órdenes ni notificaciones de estas simulaciones.

### Notificaciones para Android

1. En [Firebase Console](https://console.firebase.google.com/), registra la app
   Android con el package name `com.ranpros.avisador` y activa Firebase Cloud
   Messaging API (HTTP v1). Descarga `google-services.json` y colócalo en
   `avisador/android/app/google-services.json`; Git ignora este archivo.
2. Configura el [VPS](../ranpros_linux/README_COOLIFY.md#notificaciones-push-android)
   con una cuenta de servicio del mismo proyecto Firebase. La clave privada se
   instala únicamente en el VPS y jamás se coloca en la app.
3. Compila e instala el APK. En el móvil inicia sesión, toca la campana, activa
   **Avisar de señales compatibles**, acepta el permiso de Android y guarda.
   **Solo MEDIUM y HIGH** es opcional. La APK compilada sin `google-services.json`
   sigue sirviendo para el diario, pero no puede recibir push.

Para verificar la entrega, deja la app en segundo plano y espera una observación
compatible nueva; las anteriores a la activación no se notifican. Al tocar el
aviso se abre su ficha, con inicio de sesión si hace falta. En primer plano el
aviso aparece dentro de la app. El botón **Salir** desactiva los avisos de esa
sesión de forma deliberada; enviar la app al fondo no los desactiva.
Las notificaciones de iOS no están configuradas.

### Volatility v2 · simulación

La versión 0.3.0 añade esta vista junto a Señales. Requiere el servidor con
`VOLATILITY_V2_SHADOW=true`, medición demo e índices Volatility activos.
Muestra por vela la decisión del modelo y tres estimaciones independientes:
TP antes del SL en compra, en venta y en ninguna de las dos. «Abstenerse»
también es posible con una diferencia pequeña o una ventaja insuficiente.
Después de 60 velas se muestran los dos resultados teóricos. No hay botones
de compra ni de registro para estas simulaciones. La campana sigue asociada
exclusivamente a la medición de compatibilidad original.
