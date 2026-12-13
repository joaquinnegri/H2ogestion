# Configuración en Render

## Publicar la aplicación

1. Subí el código a un repositorio privado de GitHub. El archivo `.gitignore`
   excluye `.venv`, `data`, bases SQLite, fuentes locales, respaldos y `.env`;
   no subas contraseñas ni claves.
2. En Render, elegí **New → Web Service** y conectá ese repositorio. Usá:
   - Build command: `pip install -r requirements.txt`
   - Start command: `gunicorn app:app`
3. Configurá un disco persistente montado en `/var/data` y las variables de
   entorno indicadas abajo. El almacenamiento persistente puede tener un costo
   según el plan vigente de Render.
4. Desplegá y probá la URL HTTPS que Render asigna antes de compartirla.
   Importá desde **Respaldos** un ZIP anterior para recuperar fuentes y
   reportes; la importación no reemplaza las cuentas actuales.

## Persistencia

Agregá un disco persistente al servicio web con punto de montaje `/var/data` y
configurá `BUSCADOR_DATA_DIR=/var/data`. La base SQLite de usuarios, las fuentes
y los reportes se guardan en ese directorio. Sin un disco persistente, Render
puede descartarlos al reemplazar la instancia.

## Primer administrador

Antes del primer inicio, configurá estas variables en el servicio:

- `BUSCADOR_ADMIN_USER`: nombre de usuario inicial; por ejemplo, `admin`.
- `BUSCADOR_ADMIN_PASSWORD`: contraseña inicial única de al menos 14 caracteres.

La contraseña se guarda como hash. Estas variables solo crean la cuenta cuando
la base todavía no contiene usuarios; después, las cuentas se administran desde
`/usuarios`. No agregues contraseñas a este archivo ni al código.

La clave de sesión se genera y conserva en la base de datos. Para reemplazarla
manualmente, configurá `BUSCADOR_SECRET_KEY`; cambiarla invalida las sesiones
actuales.

## Instalar como aplicación

La app incluye manifiesto y service worker para instalarse como PWA desde la
misma dirección del sitio; no hace falta compilar un APK o un EXE y las
actualizaciones llegan al volver a abrirla. Requiere conexión a internet porque
los datos viven en el servidor; el service worker no guarda páginas privadas
fuera de línea.

- **Android:** abrí la URL HTTPS en Chrome y elegí **Instalar app** o
  **Agregar a pantalla principal**.
- **Windows:** abrí la URL HTTPS en Edge o Chrome y usá **Instalar sitio como
  aplicación**.
- **iPhone/iPad:** en Safari, usá **Compartir → Agregar a pantalla de inicio**.

La PWA requiere HTTPS. Si querés usar `fiscalizacion.h2ogestion.com.ar`, agregá
el dominio personalizado al servicio de Render, apuntá su DNS según las
instrucciones de Render y esperá a que quede activo el certificado HTTPS.
Después abrí la raíz segura del dominio (`https://fiscalizacion.h2ogestion.com.ar/`),
no el enlace HTTP con la ruta `Index.html?i=2`. No cambies el DNS del sitio
actual hasta confirmar quién lo administra y guardar cualquier contenido que
necesites conservar.

## Roles

- **Administrador:** gestiona usuarios, permisos, fuentes y avisos.
- **Analista:** ejecuta búsquedas, gestiona fuentes y actualiza estados.
- **Lector:** consulta avisos y mapas sin modificarlos.
- **Administrador general master:** es una cuenta administradora con permiso
  adicional para importar respaldos y asignar ese permiso a otras cuentas
  administradoras. La cuenta administradora inicial queda como master; las
  demás cuentas nuevas no reciben ese privilegio automáticamente.

La URL de Google Apps Script se puede configurar con
`BUSCADOR_GOOGLE_SCRIPT_URL`. Se conserva para los estados sencillos de los
avisos del reporte; el módulo de casos de **Fiscalización** usa la base de datos
compartida de la aplicación.

## Fiscalización

La pestaña **Fiscalización** reúne los avisos de los CSV de reportes y permite
cargar casos manuales. Administradores y analistas pueden asignar expediente,
estado, prioridad, responsable y próxima acción, y registrar notas en el
historial del caso. Los lectores solo consultan. El buscador y los filtros se
aplican también al archivo **Excel (.xlsx)** que se descarga desde la pestaña.

Los casos y sus seguimientos se guardan en la base SQLite del disco persistente,
por lo que los usuarios del mismo servicio ven los mismos cambios. Se incluyen
en los respaldos; al importar, se combinan con los casos actuales sin reemplazar
cuentas ni permisos.

## Respaldos

Desde **Respaldos**, las cuentas administradoras pueden crear y descargar
copias manuales. Solo un **administrador general master** puede importar un
ZIP, ya sea desde el servidor o desde un dispositivo. La aplicación intenta crear una copia
automática cada domingo a las 03:00, hora de Buenos Aires, y conserva las 12
copias más recientes en `BUSCADOR_DATA_DIR/backups` (por defecto,
`/var/data/backups`). Si el servicio estuvo detenido a esa hora, la copia
pendiente se intenta al volver a iniciar. El coordinador SQLite evita que los
workers de Gunicorn creen duplicados.

Cada ZIP contiene una instantánea consistente de SQLite, las fuentes y los
reportes disponibles. Antes de importar se crea otro respaldo de seguridad.
La importación **combina** fuentes sin duplicarlas y agrega reportes por fecha;
no reemplaza reportes existentes ni modifica usuarios, permisos o sesiones.
Los reportes HTML del archivo no se extraen: se regeneran desde sus CSV
validados. El tamaño máximo admitido para un ZIP es 64 MB.

Los ZIP incluyen hashes de contraseñas y la clave de sesión de la base de
datos. Limitá el acceso al panel y guardá las descargas en un lugar seguro.
Las copias en `/var/data` ayudan ante errores operativos, pero no protegen ante
la pérdida del disco persistente; descargá periódicamente una copia externa.

## Ubicación de obras y servicios

El rastreador intenta extraer una dirección o referencia concreta del aviso o
del documento enlazado. No utiliza las coordenadas del partido como sustituto.
Si el aviso solo identifica una localidad, el reporte muestra que la ubicación
precisa está pendiente. Los enlaces y el mapa usan el texto extraído como
búsqueda de Google Maps; verificá el resultado en el documento original.

## Búsqueda en toda la web

Configurá estas variables en Render para habilitar búsqueda y geolocalización:

- `BRAVE_SEARCH_API_KEY`: clave de Brave Search API. La búsqueda web devuelve
  hasta 20 resultados por consulta.
- `GOOGLE_MAPS_API_KEY`: clave del servicio Geocoding API, con facturación y
  restricciones de API/IP configuradas en Google Cloud.
- `BUSCADOR_MAX_GEOCODIFICACIONES`: máximo de solicitudes de geocodificación
  por ejecución. El valor predeterminado es `1` para limitar cargos; las demás
  ubicaciones mantienen el enlace de búsqueda textual en Google Maps.

No cargues claves en el código ni en el chat. La aplicación conserva solo el
`place_id` de Google (no almacena coordenadas ni direcciones devueltas por
Google) y muestra la ubicación extraída de la publicación. Google permite
almacenar el `place_id` sin límite; aplican las políticas de Google Maps
Platform al resto del contenido.

La búsqueda web presenta los resultados en el sitio. El Apps Script existente
solo gestiona estados y todavía no recibe ni guarda resultados de búsqueda.
