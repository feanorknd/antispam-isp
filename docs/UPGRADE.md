# Instalación del release y actualización

Repositorio público: **https://github.com/feanorknd/antispam-isp**.

> **2.2.7 estable:** actualización automática con el timer habilitado; también admite `--upgrade` manual. Para habilitar las operaciones web, consulte [la configuración del dashboard](DASHBOARD.md#autorizar-acciones-web-desde-nginx-220).

## Instalación nueva desde el release 2.2.7

En un servidor Debian/Ubuntu con Postfix/ISPConfig configurados:

```bash
curl -fLO https://github.com/feanorknd/antispam-isp/releases/download/v2.2.7/outbound-spam-2.2.7.tar.gz
curl -fLO https://github.com/feanorknd/antispam-isp/releases/download/v2.2.7/SHA256SUMS
sha256sum --ignore-missing -c SHA256SUMS
tar -xzf outbound-spam-2.2.7.tar.gz
sudo ./outbound-spam-2.2.7/install.sh --install-deps
```

`--install-deps` solicita a apt **únicamente `postfix-sqlite`**, sin paquetes recomendados. Python 3.8+ y Postfix deben estar instalados previamente; las demás herramientas utilizadas por las funciones que se activen se preparan fuera del instalador. Omitir la opción si el módulo ya está presente. El instalador no configura un servidor ISPConfig desde cero ni sustituye la configuración del MTA.

Por defecto instala en `/root/scripts`. Admite `--target /otra/ruta` y `--config /ruta/privada.conf`. En una instalación nueva crea una configuración privada con avisos desactivados y sin destinatarios ficticios ni excepción ficticia de boletín.

Editar esa configuración, establecer las direcciones reales y habilitar las acciones elegidas:

```bash
nano /root/scripts/outbound-spam.conf
/root/scripts/outbound-spam.sh --install-postfix-guard
/root/scripts/outbound-spam.sh --doctor
/root/scripts/outbound-spam.sh --configure-postfix
/root/scripts/outbound-spam.sh --install-service
/root/scripts/outbound-spam.sh --install-monit
systemctl status outbound-spam.service
```

**`--install-postfix-guard` instala/configura tanto el guard SMTP AUTH como la ACL local de sendmail/postdrop si `monitor_local=true` (valor predeterminado). No hay que ejecutar `--install-local-guard` aparte.** Usar este último solo para instalar la protección local por separado. Con `monitor_local=false`, `--install-postfix-guard` instala únicamente el guard SMTP. Los bloqueos automáticos dependen del monitor y de las acciones `block_smtp`/`block_local` elegidas en la configuración.

El paquete incluye el instalador, los dos scripts, todos los módulos Python/Bash, ejemplo de configuración, manifiesto con hashes y documentación. No incluye pruebas, logs, bases de datos ni copias de servidores.

## País opcional en los rechazos SMTP

El panel muestra la IP del cliente que vio Postfix, también en rechazos anteriores si todavía se puede recuperar de su detalle o de la cola asociada. Si había un relay SMTP, la IP puede ser la de ese relay.

Para añadir el país, el panel consulta `/etc/nginx/geo/GeoLite2-Country.mmdb` en el servidor, con el módulo opcional `maxminddb` (`sudo apt install python3-maxminddb` en Debian/Ubuntu). El archivo debe ser legible por el servicio. Se muestra el nombre en español si está disponible. Si falta el módulo o la base, la consulta falla o la IP no tiene país, el panel muestra solo la IP. No se envían consultas a servicios externos.

## Actualizar un servidor instalado

```bash
sudo /root/scripts/outbound-spam.sh --upgrade
```

El comando consulta `/releases/latest` de la API pública de GitHub. Solo acepta releases estables con versión `X.Y.Z` o `vX.Y.Z`; no requiere token de GitHub. Desde 1.3.1, si no hay una versión superior también completa las variables ausentes del archivo privado y sincroniza su `.conf.example`, sin detener ni reiniciar servicios.

Cuando hay una versión más moderna:

1. Descarga el paquete oficial y `SHA256SUMS` mediante HTTPS.
2. Verifica el SHA-256 antes de extraer y valida rutas, tipos de archivos y hashes internos. No extrae enlaces ni rutas que puedan salir del directorio de preparación.
3. Detiene la unidad propia si estaba activa, antes de tomar el bloqueo de operaciones. Un demonio manual activo debe detenerse expresamente.
4. Espera las operaciones manuales y guarda una copia privada del estado y del código anterior.
5. Ejecuta la preparación/migración con el código candidato. Desde 1.3.1 completa todas las variables del `.conf` antes de activar el código. Instala la ACL local y valida/recarga Postfix si aún no estaba instalada. No evalúa nuevos excesos ni ejecuta acciones de contraseña, aviso o cola durante esta preparación.
6. Activa la versión completa mediante un cambio atómico de `current` y actualiza los puntos de entrada propios.
7. Vuelve a iniciar el servicio únicamente si estaba activo.

Al preparar 1.2.2 se añaden al final de la configuración `status_http_host=127.0.0.1` y `status_http_port=23456` si faltan. Se preservan los valores existentes. El servicio debe estar instalado y activo; el upgrade conserva su estado activo/parado. Retirar cualquier programación antigua. Si el puerto está ocupado el servicio no podrá arrancar.

Desde el actualizador 1.0.2 se revisa también la definición systemd existente. Una unidad propia intacta se actualiza con la plantilla del candidato si declara `service_unit_api=1`; se guarda su copia y se ejecuta `daemon-reload`. Se preservan `ExecStart` (incluidos config/ruta de estado), el estado parado/activo y los archivos `.service.d/`. Una unidad base personalizada se conserva y se informa de ello. Si falla `daemon-reload` antes del arranque nuevo se restaura la definición anterior junto con código/estado.

### Actualización automática desde 2.1.0

La preparación candidata instala `outbound-spam-update.service` y `outbound-spam-update.timer` junto a la unidad indicada por `service_unit` (los nombres derivan de esa unidad). Ejecuta `daemon-reload` y `enable --now` del timer si `auto_update=true`. Esto funciona aunque el upgrade lo esté ejecutando el código antiguo: no requiere volver a instalar el servicio ni ejecutar comandos adicionales. El demonio nuevo también reconcilia esas unidades al arrancar. El servicio analizador conserva su estado activo/parado.

El `.conf` recibe `auto_update=true` y `auto_update_interval=3600` solo si faltan. La primera comprobación es aproximadamente una hora después de activar el timer; las siguientes, una hora después de terminar la anterior, con precisión de un minuto. Cada ejecución usa `--upgrade --automatic`, consulta solo releases estables superiores y aplica la misma verificación HTTPS/SHA-256 y migración de configuración que el comando manual. No comparte el grupo de procesos del analizador: puede detenerlo y arrancarlo sin matarse a sí misma. Los fallos se registran en journal/log y el timer vuelve a intentarlo en el siguiente intervalo.

```bash
systemctl is-enabled outbound-spam-update.timer
systemctl is-active outbound-spam-update.timer
systemctl list-timers outbound-spam-update.timer
journalctl -u outbound-spam-update.service -n 50
```

Para desactivarlo, guardar `auto_update=false` y reiniciar `outbound-spam.service`; se deshabilita/detiene el timer. La ruta automática también lee la configuración vigente antes de consultar GitHub y no actualiza si está desactivada. Cambiar `auto_update_interval` y reiniciar el analizador aplica inmediatamente el nuevo intervalo. `--upgrade` manual sigue disponible. Retirar el servicio con `--uninstall-service` retira también las unidades gestionadas de actualización.

El primer upgrade a 2.1.0 debe lanzarse manualmente en cada servidor. Los contadores nuevos arrancan desde el cursor operativo existente; no se convierten cifras históricas del dashboard en incidentes retroactivos.

El empaquetador verifica el inventario de variables y la migración completa/idempotente de una configuración privada en **cada construcción de release**. Mantiene los valores originales y prueba también una desactivación explícita de actualizaciones.

### Histórico y dashboard: salto directo a 2.0.0

El propio `--upgrade` de los paquetes publicados 1.3.0, 1.3.1, 1.3.2, 1.3.3 y 1.3.4 puede validar y desplegar 2.0.0. No hace falta actualizar antes el instalador ni pasar por 1.5. El paquete conserva los nombres de componentes originales; el trabajador, la API y los recursos web se integran dentro de `lib/runtime.py`, con sus hashes declarados en el manifiesto. Los fuentes legibles siguen separados en Git.

La preparación candidata incorpora `analytics_enabled=true` y `analytics_outbox_mb=64` si faltan, además de cualquier variable anterior ausente. Respeta valores ya definidos, incluidas la desactivación explícita de estadísticas, host/puerto y acciones de protección. El esquema operativo sigue siendo 4; el histórico nuevo utiliza una SQLite independiente y empieza con la nueva captura. Un histórico de las pruebas 1.5.x se conserva.

Al reanudarse el servicio, arranca automáticamente un único trabajador y el panel responde en `http://127.0.0.1:23456/dashboard/` (o host/puerto configurados). No se ejecutan cambios de contraseña, avisos ni operaciones de cola durante la preparación. Si el servicio estaba parado, permanece parado hasta que el administrador lo arranque.

La raíz HTTP de estado y Monit se conservan. Para publicar el dashboard bajo `/spam-status/` se necesita el bloque de proxy descrito en [DASHBOARD.md](DASHBOARD.md#nginx-conservar-spam-status-y-añadir-spam-status); un include antiguo con solo `location = /spam-status` sigue sirviendo únicamente el estado. El actualizador no reescribe configuraciones Nginx ajenas.

### Dominio registrable de webs: corrección 1.3.3

La lista de dominios propios incorpora el dominio registrable de cada web/alias/subdominio asociado. Por ejemplo, `app.gremisat.com` y `repostajes.gremisat.com` añaden un único `gremisat.com`; `app.empresa.com.es` añade `empresa.com.es` y `app.empresa.co.uk` añade `empresa.co.uk`.

El paquete incluye la Public Suffix List (ICANN y PRIVATE) y los actualizadores anteriores pueden instalarla con el mismo manifiesto/API. Tras `--upgrade`, verificar `--version` y `--inspect-local-user web6 --sender correo@gremisat.com`: debe aparecer `gremisat.com` y `foreign=false` si esos subdominios pertenecen a la web. Los mensajes ya clasificados conservan su instantánea; los incidentes y bloqueos existentes se mantienen. Detalles en [LOCAL_SUBMISSION.md](LOCAL_SUBMISSION.md#dominio-registrable-desde-133).

### Alias ISPConfig con usuario NULL: corrección 1.3.2

Corrige `Respuesta web_domain de ISPConfig no válida` cuando un alias tiene `system_user=NULL`, dato válido en ISPConfig. Se interpreta como ausencia de usuario propio y se hereda la asociación de la web padre. El ID padre no se convierte en un nombre `webN`: se utiliza el usuario UNIX registrado en esa web. No modificar los registros SQL para actualizar.

Tras `--upgrade`, comprobar `--version` y `--doctor`. Los errores de formato restantes identifican fila, `domain_id` y campo sin publicar el contenido de los datos. Se conserva la ampliación automática de configuración de 1.3.1, esquema 4 y API de upgrade/systemd 1.

### Configuración completa automáticamente desde 1.3.1

El `.conf.example` versionado es el inventario de variables que debe contener el `.conf`. Cada upgrade añade **todas** las ausentes, aunque ya estuvieran en el ejemplo de la versión anterior. Este contrato se aplica también a futuras variables y a instalaciones sobre una configuración privada preexistente.

La ampliación se antepone en un bloque `OUTBOUND-SPAM CONFIG COMPLETION`, con valores predeterminados del candidato y tipos Bash correctos para arrays indexados/asociativos. El contenido previo se conserva después del bloque, para que las asignaciones del usuario sigan prevaleciendo. Se valida sintaxis, configuración completa y equivalencia de valores efectivos antes de escribir. Si todo estaba completo no se reescribe el archivo.

Se guarda respaldo privado `config-completion-backup-*.json` en `/var/lib/outbound-spam/` y se actualiza la última configuración válida. Los errores de escritura restauran archivo y caché cuando siguen intactos. El actualizador nuevo reconoce su bloque y puede retirarlo en un rollback previo al arranque, sin deshacer ediciones externas. Si el actualizador anterior falla después de una preparación ya completada, puede conservar las variables añadidas; sus valores previos siguen prevaleciendo y el respaldo permite revisar la ampliación.

El resultado del actualizador nuevo incluye `config_variables_added` y deja `missing_new_variables=[]`. El primer salto desde 1.3.0 utiliza todavía su actualizador, que puede mostrar los campos antiguos; el candidato 1.3.1 completa igualmente el archivo. Las repeticiones desde 1.3.1 son idempotentes y también reparan un ejemplo de instalación incompleto usando la copia versionada.

### Protección de webs PHP/sendmail en 1.3.0

El upgrade normal instala automáticamente `!hash:/etc/postfix/outbound-spam-submit-blocked` al principio de `authorized_submit_users`, conservando su política anterior. Ejecuta `postfix check` y un `reload` de esa instancia; los incidentes posteriores solo actualizan el mapa, sin reload. El proceso es idempotente y se aplica también cuando quien ejecuta la actualización es el código público 1.2.2.

Los valores por defecto son `monitor_local=true` y `block_local=true`. Desde 1.3.1 se escriben en el archivo privado si faltan; una asignación existente prevalece. Si ambos están activos, la preparación instala el bloqueo local. Los límites generales y las acciones `notify`/`hold_queue` existentes se reutilizan. El bloqueo local es independiente de `block_smtp`; `reset_password` solo afecta a identidades SASL.

El esquema privado se migra de 3 a 4. El primer upgrade marca calentamiento para la nueva cobertura local. Antes de considerar completa esa ventana deben haberse leído los nuevos pickup; no se atribuyen sobres históricos sin prueba de UID.

La instalación conserva un respaldo privado de la política y rehúsa sobrescribir modificaciones posteriores del administrador. El actualizador nuevo incluye esta migración en su rollback previo al arranque. Los actualizadores antiguos conservan sus propias reglas de rollback: si el fallo ocurre después de que el candidato haya instalado la ACL vacía, esta puede permanecer instalada junto al código anterior; `postfix-submit-backup.json` permite revisar la política original. La propia instalación de la ACL revierte su parámetro si falla su validación/recarga.

Guía de funcionamiento, alcance y comandos de validación real: [LOCAL_SUBMISSION.md](LOCAL_SUBMISSION.md).

### Parche 1.2.1 para colas Postfix con subdirectorios

Ejecutar `--upgrade` normalmente. El parche reconoce las cabeceras de sobres planas y con subdirectorios de hash, conservando configuración, estado, historial, bloqueos y retenciones. No requiere cambiar `hash_queue_names` ni `hash_queue_depth` en Postfix. Los mensajes registrados con sobre incompleto se vuelven a consultar en la siguiente pasada; no borrar SQLite, recovery ni el cursor para aplicar esta corrección. El calentamiento se conserva y sigue siendo informativo.

### Actualización desde 1.1.0 a 1.2.0 o posterior

Se utiliza el `--upgrade` habitual, conservando configuración y estado. Los comandos `--set-custom-limit` y `--set-ignore` quedan disponibles después de actualizar; no requieren cambios previos en la configuración ni reinicio adicional. La actualización por sí sola no añade el bloque de reglas por cuenta: se crea al guardar una regla con los nuevos parámetros.

### Migración desde 1.0.x a 1.1.0 o posterior

El primer upgrade utiliza todavía el actualizador instalado. Por ello el paquete de 1.3.4 incluye también `antispam-isp-1.3.4.tar.gz`, un paquete de compatibilidad con el mismo código y manifiesto que el principal. El repositorio de GitHub conserva su URL histórica; el nombre operativo del programa y del paquete principal es **outbound-spam**.

La preparación de 1.1.0 traslada el almacenamiento de `/root/scripts/.antispam/` a `/var/lib/outbound-spam/`. Durante el cierre del actualizador antiguo se mantiene un alias transitorio; un finalizador privado espera su bloqueo y la limpieza de la descarga, y retira ese alias y la caché antigua automáticamente. Se registra `migracion_completada` en el log. El código nuevo y el servicio ya utilizan la ubicación nueva, incluso durante ese cierre. El traslado también contempla sistemas de archivos distintos para `/root` y `/var`.

El instalador de 1.1.0 realiza la misma migración de forma síncrona cuando se ejecuta sobre una instalación anterior. Si falla antes de arrancar el nuevo servicio, restaura las rutas anteriores junto con el estado y los puntos de entrada.

La configuración operativa conserva sus asignaciones y valores. Desde 1.3.1, las variables ausentes se incorporan automáticamente como se describe arriba. El ejemplo se actualiza con el de la distribución y ambos archivos contienen el inventario completo de variables requeridas.

Una actualización no regenera una configuración desaparecida: se cancela antes de cambiar el programa. En una instalación nueva solo se crea la configuración si no existía. También se conservan el estado, reservas de avisos, retenciones, bloqueos y decisiones de relay. En 1.3.0 se amplía la configuración de Postfix con la ACL local descrita arriba. Se actualiza el ejemplo y, si existe, el comprobador Monit gestionado.

## Distribución instalada

```text
/root/scripts/outbound-spam.sh
/root/scripts/outbound-spam.conf
/root/scripts/outbound-spam-status.sh
/root/scripts/outbound-spam.conf.example
/var/lib/outbound-spam/current -> releases/1.3.4
/var/lib/outbound-spam/releases/1.3.4/
/var/lib/outbound-spam/installation.json
/var/lib/outbound-spam/upgrade.lock
/var/lib/outbound-spam/upgrade-backup-*/
/var/lib/outbound-spam/outbound-spam.conf.last-good.json
/var/lib/outbound-spam/state.sqlite3
/var/lib/outbound-spam/status.json
/var/lib/outbound-spam/recovery/
/var/log/outbound-spam.log
/etc/logrotate.d/outbound-spam
```

Los módulos y documentación están dentro de la versión instalada. El lanzador fija `OUTBOUND_SPAM_BASE` para la configuración y `OUTBOUND_SPAM_CODE` para usar un conjunto coherente de módulos. Se conservan las versiones anteriores y las copias de actualización.

Directorios privados: root y modo 0700; scripts: 0700; configuración, estado, respaldos y log: 0600. La unidad systemd sigue ejecutándose como root y Monit conserva su comprobador gestionado. Los mapas de Postfix mantienen sus permisos específicos `root:postfix`/0640 en `/etc/postfix`, necesarios para las consultas del MTA. Los archivos ajenos presentes en el directorio de scripts se respetan. Un `state_dir` personalizado sigue siendo la ubicación del estado de esa instancia; el almacenamiento del programa y la caché están en `/var/lib/outbound-spam/`.

Instalación y upgrade crean el log y su rotador. Véase [LOGGING.md](LOGGING.md).

La ACL de inyección local utiliza fuente/índice root/0644 en `/etc/postfix/outbound-spam-submit-blocked[.db]`, legibles por los usuarios ejecutores de sendmail/postdrop. Solo publica logins; su respaldo y las evidencias permanecen privados.

Una instalación plana anterior se convierte ejecutando `install.sh` del paquete nuevo. Se preserva el directorio `lib/` antiguo para no ocultar utilidades ajenas; el lanzador pasa a utilizar la distribución versionada. `--upgrade` requiere haber realizado esa instalación con gestor de releases.

## Fallos y recuperación de una actualización

Un fallo de descarga, checksum, validación o preparación conserva la versión anterior. Si todavía no se inició el nuevo servicio, se restauran el estado anterior y el punto de entrada y se intenta reactivar la unidad anterior.

Después de intentar iniciar el nuevo servicio no se rebobina automáticamente SQLite: el nuevo proceso podría haber enviado avisos o aplicado acciones. Si falla ese arranque se mantiene la versión preparada y su estado, se devuelve un error y se indica revisar `systemctl`/`journalctl`. Las copias privadas permiten una recuperación administrativa controlada.

Una operación manual que estuviera esperando durante el cambio de versión debe volver a ejecutarse: no se deja que código antiguo abra el estado después de activar un release nuevo.

El actualizador no sustituye la revisión de los cambios de versión. Las futuras distribuciones deben mantener el contrato `upgrade_api=1` y el modo de preparación; los paquetes incompatibles o sin los componentes requeridos se rechazan.
