# AWG Split Gate — web UI

Веб-интерфейс управления шлюзом (репозиторий и пути установки по-прежнему `awg-uplink`).

Сейчас:
- Есть **авторизация**: отдельная страница входа + digest (challenge-response) и cookie-сессия `AWGSESS`.
- Можно несколько администраторов. Пароли хранятся как scrypt-хеш в `admins.json`. Digest HA1 = SHA-256(`realm:password`).
- До входа `/` показывает обложку сайта. Сервер вставляет кнопку «Войти», заголовок вкладки и favicon. Страница входа использует название, favicon и заголовок обложки. HTML обложки хранится одним файлом и меняется с экрана «Сайт».
- Разделы панели открываются отдельными экранами: обзор, интерфейсы, AmneziaVPN, туннели, маршрутизация, DNS, уведомления, MTProto, сайт, администраторы.
- Настройки применяются через существующие API. Геомаршрутизация использует mihomo.

## Запуск (локально на сервере)

Требуется Python 3. При первом старте `AWG_UI_USER` и `AWG_UI_PASS` переносятся в хешированное хранилище.

```bash
cd webui
AWG_WEBUI_CFG_DIR=/tmp/awg-webui-cfg AWG_UI_USER=admin AWG_UI_PASS=admin python3 server.py --host 0.0.0.0 --port 8080
```

Откройте в браузере: `http://<server-ip>:8080/` (обложка сайта; «Войти» открывает `/login.html`)

## Запуск под дополнительным путём

Например, если нужно обслуживать UI как `ip:port/ui/`:

```bash
cd webui
AWG_WEBUI_CFG_DIR=/tmp/awg-webui-cfg AWG_UI_USER=admin AWG_UI_PASS=admin python3 server.py --host 0.0.0.0 --port 8080 --base-path /ui/
```

## Параметры

- `AWG_UI_USER` / `AWG_UI_PASS`: нужны только для первого переноса, если `admins.json` ещё нет
- `AWG_WEBUI_CFG_DIR`: каталог конфигурации (по умолчанию `/etc/awg-uplink-webui`)
- `AWG_WEBUI_ADMINS_FILE`: путь к файлу администраторов

Если хранилища нет и переносить нечего, сервер откажется стартовать.

Сброс администратора на сервере: `sudo awg-uplink-webui-reset-admin` (логин `admin`, пароль по умолчанию `change-me`).

## Отключить авторизацию (для отладки)

```bash
cd webui
python3 server.py --host 0.0.0.0 --port 8080 --no-auth
```
