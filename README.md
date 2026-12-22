# Hosting Service

Учебный сервис аренды виртуальных серверов. В личном кабинете можно выбрать тариф, оплатить заказ и управлять VPS. Стенд имитирует оплату и установку ОС без списания денег. Сервис записывает IP и имя сервера в базу данных. Подключиться к учебному VPS по SSH нельзя.

[Установка](#установка) · [Первый запуск](#первый-запуск) · [Как пользоваться](#как-пользоваться) · [Проверки](#проверки) · [Повторный запуск](#остановка-и-повторный-запуск)

[Схема сети (SVG)](output/defense/architecture_extended.svg) · [Схема для печати (PDF)](output/defense/architecture_extended.pdf) · [Презентация (PDF)](output/defense/hosting-defense.pdf) · [Слайды (PPTX)](output/defense/hosting-defense.pptx)

## Архитектура

Стенд работает на одном узле Kubernetes. k3d запускает K3s в Docker. В пространстве имён `hosting` развёрнуты пять сервисов FastAPI. Запросы к приложению проходят через Nginx, который завершает TLS, применяет правила ModSecurity и ограничивает частоту запросов по IP.

| Сервис | Задача |
| --- | --- |
| [auth](services/auth/app/routes.py) | Регистрирует пользователей, выдаёт JWT и управляет ролями. |
| [product](services/product/app/routes.py) | Показывает тарифы, кеширует их в Redis на 5 минут и создаёт заказы. |
| [payment](services/payment/app/routes.py) | Фиксирует оплату в PostgreSQL. [Фоновый обработчик](services/payment/app/delivery.py) отправляет задания в RabbitMQ. |
| [provisioning](services/provisioning/app/consumer.py) | Получает задания из очереди, проверяет оплату, назначает серверу IP и переводит его в состояние `active`. |
| [management](services/management/app/routes.py) | Показывает VPS владельца, обрабатывает запуск, остановку, перезагрузку и сброс пароля. |

[HAProxy](haproxy/haproxy.cfg) по очереди распределяет запросы к `/api/products/` между двумя готовыми подами `product` по алгоритму Round Robin. Оба пода обслуживают запросы одновременно. Их адреса HAProxy получает через DNS сервиса `product-headless`.

Приложения подключаются к ведущему PostgreSQL через `pg-write`. Второй экземпляр получает поток изменений от ведущего. При отказе ведущего оператор запускает сценарий переключения. У кворумной очереди RabbitMQ три участника. При потере лидера два оставшихся участника автоматически выбирают нового. На одном ноутбуке можно проверить отказ отдельного процесса, но потеря всего узла остановит стенд.

[Сетевые политики](scripts/final/policies.py) по умолчанию запрещают входящие соединения между подами. Отдельные правила разрешают нужные пары сервисов и порты. На уровне API [проверка прав](services/common.py) для каждого защищённого запроса читает актуальные разрешения из PostgreSQL. Отзыв права действует и для ранее выданного токена.

[![Сеть Hosting Service, маршруты API, базы данных и мониторинг](output/defense/architecture_extended.png)](output/defense/architecture_extended.svg)

На схеме показан один запуск полного стенда. Адреса подов и имя ведущего PostgreSQL могут измениться.

## Режимы запуска

| Режим | Состав | Где проверено |
| --- | --- | --- |
| `core` | Личный кабинет, API, WAF, HAProxy, PostgreSQL, Redis и RabbitMQ | Mac ARM64, 8 ГБ |
| `metrics` | Всё из `core`, а также Prometheus, экспортёры и Grafana | Mac ARM64, 8 ГБ |
| `full` | Всё из `metrics`, а также Fluent Bit и Splunk Enterprise | Windows, Ubuntu в WSL2, x86-64, 16 ГБ |

Для знакомства с приложением достаточно `core`. Для проверки оповещений Splunk нужен `full`. Скрипт разрешает этот режим только на x86-64.

## Установка

Понадобятся Git, Python 3.10 или новее, OpenSSL, Docker Desktop с Linux-контейнерами, k3d и kubectl. При первом запуске нужен интернет для загрузки образов и зависимостей. Встроенный Kubernetes Docker Desktop включать не нужно.

### 1. Подготовка системы

**macOS.** Запустите Docker Desktop. Установите недостающие утилиты через Homebrew.

```bash
brew install git python openssl@3 k3d kubectl
export PATH="$(brew --prefix openssl@3)/bin:$PATH"
```

**Windows с WSL2.** Если Ubuntu ещё не установлена, выполните в PowerShell от имени администратора `wsl --install -d Ubuntu` и перезагрузите компьютер. Запустите Docker Desktop, откройте Settings, затем Resources и WSL Integration. Включите интеграцию с Ubuntu. Дальше выполняйте команды в терминале Ubuntu.

```bash
sudo apt-get update
sudo apt-get install -y git curl ca-certificates openssl python3 python3-venv
```

### 2. Склонировать исходники

На обеих платформах используйте домашнюю папку текущего пользователя. Если стенд уже установлен, откройте прежний каталог проекта с папкой `.final` и перейдите к разделу «Остановка и повторный запуск».

```bash
cd "$HOME"
git clone https://github.com/FreeCadelca/Hosting_app_uni_project.git hosting-final
cd hosting-final
```

Все дальнейшие команды выполняются из корня проекта.

### 3. Установить k3d и kubectl в Ubuntu x86-64

На macOS пропустите этот шаг. В WSL2 следующий блок устанавливает проверенные версии k3d 5.8.3 и kubectl 1.31.5 в `.final/bin`. Если контрольные суммы не совпали, остановите установку.

```bash
(
  set -eu
  test "$(uname -m)" = x86_64
  bin="$PWD/.final/bin"
  mkdir -p "$bin"
  tmp=$(mktemp -d)
  cd "$tmp"
  curl -fL --retry 3 https://github.com/k3d-io/k3d/releases/download/v5.8.3/k3d-linux-amd64 -o k3d
  curl -fL --retry 3 https://dl.k8s.io/release/v1.31.5/bin/linux/amd64/kubectl -o kubectl
  echo 'dbaa79a76ace7f4ca230a1ff41dc7d8a5036a8ad0309e9c54f9bf3836dbe853e  k3d' | sha256sum -c -
  echo 'fbecbfd375b3686002c2e81d51c390172f5ffba3d6b47920d55342cb03f557af  kubectl' | sha256sum -c -
  install -m 755 k3d kubectl "$bin/"
)
```

### 4. Проверить окружение

В каждом новом терминале из корня проекта задавайте `PATH` и `KUBECONFIG`. Первая переменная помогает найти утилиты проекта, вторая выбирает отдельную конфигурацию Kubernetes. На macOS перед работой с сертификатами также повторите команду `export PATH` из шага 1.

```bash
export PATH="$PWD/.final/bin:$PATH"
export KUBECONFIG="$PWD/.final/config"
python3 --version
docker version
docker image save --help | grep -- --platform
k3d version
kubectl version --client
k3d cluster list
```

Docker должен отвечать и как клиент, и как сервер. Для загрузки образов в K3s нужна поддержка `docker image save --platform`. Скрипты используют локальный Docker через Unix-сокет. Переменная `DOCKER_HOST` должна быть пустой.

Если в списке уже есть `hosting-final`, а в текущей папке отсутствует `.final/uid`, найдите исходный каталог этого кластера. Не разворачивайте поверх него другую копию.

## Первый запуск

В первом терминале запустите базовый стенд.

```bash
sh scripts/final/deploy.sh core
kubectl --context k3d-hosting-final -n hosting get pods,svc,pvc
```

[Скрипт развёртывания](scripts/final/deploy.py) создаёт кластер `hosting-final`, собирает образы, выпускает локальные сертификаты и применяет конфигурацию Kubernetes. API кластера слушает `127.0.0.1:16443`. Убедитесь, что оба пода `product` готовы, а тома получили статус `Bound`.

**Сохраните папку `.final` в каталоге проекта.** В ней находятся конфигурация кластера, пароли, закрытые ключи и сведения о состоянии базы данных. Не публикуйте эту папку и не переносите её на другой стенд.

Для базового режима сразу переходите к открытию доступа. Если нужен мониторинг, выберите один из вариантов.

**Prometheus и Grafana**

```bash
sh scripts/final/deploy.sh metrics
```

**Полный стенд со Splunk Enterprise**

Сначала ознакомьтесь с [условиями Splunk](https://www.splunk.com/en_us/legal/splunk-general-terms.html) и [условиями запуска контейнера](https://github.com/splunk/docker-splunk). Следующая команда передаёт согласие с условиями. Выполняйте её только после принятия условий владельцем лицензии.

```bash
SPLUNK_ACCEPT_LICENSE=yes sh scripts/final/deploy.sh full
```

Дождитесь завершения установки. В режиме `full` скрипт ждёт первого события в индексе `hosting`. Для проверки оповещений лицензия должна поддерживать эту функцию.

### Открыть доступ

В первом терминале запустите проброс портов и оставьте его работать.

```bash
sh scripts/final/access.sh
```

Во втором терминале проверьте HTTPS и готовность приложения. Если проект лежит в другом каталоге, укажите его в первой строке.

```bash
cd "$HOME/hosting-final"
export PATH="$PWD/.final/bin:$PATH"
export KUBECONFIG="$PWD/.final/config"
curl --fail --cacert .final/ca/root.pem https://localhost:8443/api/auth/hello
```

Ожидаемый ответ `{"message":"hello-world"}`. Для работы в браузере создайте отдельный профиль Firefox и импортируйте в список центров сертификации только `.final/ca/root.pem` с доверием для веб-сайтов. В Ubuntu команда `wslpath -w "$PWD/.final/ca/root.pem"` покажет путь для Windows.

## Как пользоваться

1. Откройте [Hosting Service](https://localhost:8443/). Если интерфейс открылся на английском, выберите RU. Нажмите «Регистрация».
2. Укажите полный тестовый адрес, например `student@hosting.test`, и новый пароль. Для регистрации через браузер пароль должен содержать не менее 8 символов и занимать не более 72 байт в UTF-8. Нажмите «Создать аккаунт».
3. Выберите тариф, нажмите «Заказать», проверьте сумму и нажмите «Оплатить».
4. Дождитесь статуса «Активен» в разделе «Мои серверы». Если установка ещё идёт, нажмите «Обновить». Повторно оплачивать заказ не нужно.
5. Остановите VPS и запустите его снова. При сбросе пароля новый пароль отображается один раз в течение 30 секунд.

На путь от загрузки страницы до активного VPS уходит семь запросов. Лимит на порту 8443 составляет 10 запросов за последние 60 секунд с одного IP. Вкладки браузера и curl через один туннель делят квоту. При ответе `429` подождите указанное в `Retry-After` число секунд.

### Учётные записи и панели

Выполните нужную команду в личном терминале на том компьютере, где развёрнут стенд. Пароли создаются при установке.

| Интерфейс | Режим | Логин | Как узнать пароль |
| --- | --- | --- | --- |
| [Администрирование](https://localhost:8443/) | Все | `admin@hosting.test` | `python3 scripts/final/password.py admin` |
| [Grafana](https://localhost:8444/d/hosting/hosting-service) | `metrics`, `full` | `admin` | `python3 scripts/final/password.py grafana` |
| [Prometheus](https://localhost:8445/targets) | `metrics`, `full` | `operator` | `python3 scripts/final/password.py prometheus` |
| [Splunk Web](https://localhost:8446/) | `full` | `admin` | `python3 scripts/final/password.py splunk` |

Для проверки прав войдите администратором в отдельной вкладке. В разделе «Доступ» создайте роль, разрешите `servers.read` и `servers.control`, затем назначьте роль клиенту. В кабинете клиента остановите VPS. Отзовите `servers.control` у роли и попробуйте запустить VPS из кабинета клиента. Список останется доступен, а запуск вернёт `403`. После проверки верните пользователю роль `client`.

## Проверки

Запускайте проверки по одной во втором терминале на тестовых данных. Начните с основного сценария.

```bash
python3 scripts/final/check.py normal
```

Для остальных проверок замените `normal` на имя сценария из таблицы.

| Сценарий | Что проверяет |
| --- | --- |
| `load` | Нагрузка k6 через HAProxy, работа с одним подом каталога и возврат второго |
| `slo` | 360 запросов к каталогу за час. Для короткой пробы укажите `slo --samples 6` |
| `security` | Права, фильтрация по IP, замена сертификата и правила WAF |
| `network` | Временный запрет доступа от Nginx к auth и восстановление связи |
| `backup` | Создание дампа и восстановление данных в отдельных тестовых БД |
| `postgres`, `rabbitmq` | Отказ ведущего PostgreSQL или лидера очереди и восстановление работы |
| `alerts` | События и два оповещения Splunk в режиме `full` |

**Проверки `postgres` и `rabbitmq` аварийно останавливают ведущий экземпляр PostgreSQL или лидера очереди RabbitMQ.** Не запускайте другие операции одновременно с ними. Если проверка прервалась, выполните `python3 scripts/final/check.py recover`, затем повторите развёртывание в прежнем режиме.

### Браузер

Для автоматической проверки покупки установите Playwright в отдельное окружение. За минуту до проверки и во время неё не обращайтесь к приложению через туннель из других окон.

```bash
python3 -m venv .final/venv
.final/venv/bin/python -m pip install playwright
.final/venv/bin/python -m playwright install chromium
.final/venv/bin/python tests/browser.py
```

В Ubuntu при нехватке системных библиотек выполните `.final/venv/bin/python -m playwright install-deps chromium`. Флаг `--roles` добавляет проверку отзыва и возврата прав. Для проверки панелей Grafana запустите `.final/venv/bin/python tests/browser.py --grafana` в режиме `metrics` или `full`.

### Оповещения Splunk

В режиме `full` сначала выполните `python3 scripts/final/check.py load`, чтобы в индекс попали события k6. Проверьте источники в Splunk Web запросом `index=hosting | stats count by component pod`. После предыдущих проверок с блокировками выждите две минуты.

Запустите `python3 scripts/final/check.py alerts`. Сценарий временно прерывает доступ к auth и превышает лимит запросов. В разделе Triggered Alerts должны появиться два новых срабатывания.

- `AuthUnavailable` фиксирует минимум два разных запроса к `/api/auth/health` с кодом 502 или 504.
- `WafBurst` фиксирует минимум три блокировки по лимиту с одного IP.

[Оба поиска](monitoring/splunk/savedsearches.conf) выполняются каждую минуту по событиям за последние две минуты. Проверка также ждёт окончания этого окна и проверяет отсутствие повторных оповещений.

## Остановка и повторный запуск

Чтобы закрыть доступ, нажмите `Ctrl+C` в терминале с туннелем. Для остановки кластера без удаления томов выполните `k3d cluster stop hosting-final`.

После перезагрузки запустите Docker Desktop. В Windows работайте в том же дистрибутиве Ubuntu.

```bash
cd "$HOME/hosting-final"
export PATH="$PWD/.final/bin:$PATH"
export KUBECONFIG="$PWD/.final/config"
k3d cluster list
cat .final/mode
```

Если в столбце `SERVERS` указано `0/1`, выполните `k3d cluster start hosting-final`. При `1/1` сразу проверьте поды.

```bash
kubectl --context k3d-hosting-final -n hosting get pods
```

У подов PostgreSQL и RabbitMQ задано `restartPolicy: Never`. Если после запуска кластера `pg-a`, `pg-b` или `rmq1`, `rmq2`, `rmq3` остаются в состоянии `Error` или `Completed`, повторите команду развёртывания для режима из `.final/mode`. Для `full` действуют те же условия лицензии. Когда рабочие поды готовы, запустите `sh scripts/final/access.sh` один раз.
