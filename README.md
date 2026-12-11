# Ограничение HTTP Flood на уровне L7 с помощью Nginx

Локальный стенд показывает, какие запросы Nginx отклоняет до обращения к Flask и как это влияет на загрузку процессора. Python запускает cURL, сопоставляет ответы с журналами серверов и сохраняет результаты в CSV.

Оба сервера слушают только `127.0.0.1`. Для экспериментов достаточно одного компьютера. Результаты характеризуют нагрузку с одного IP-адреса и не позволяют оценить устойчивость к распределённой атаке.

| Адрес | Назначение |
|---|---|
| `http://127.0.0.1:18080/api/status` | Nginx проверяет частоту запросов и передаёт разрешённые запросы во Flask |
| `http://127.0.0.1:18081/status` | Прямое обращение к Flask без прокси |
| `http://127.0.0.1:18080/health` | Проверка самого Nginx. Ответ не зависит от состояния Flask |

## Подготовка в Windows

Понадобятся PowerShell, Python 3.12 или 3.14 и `curl.exe`. Откройте PowerShell в папке проекта, где находятся `nginx.conf` и скрипты Python. Все команды ниже выполняются из этой папки.

### 1. Установите зависимости

```powershell
python --version
curl.exe --version
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r .\requirements.txt psutil==7.2.2
```

В `requirements.txt` указан Flask. Для измерения загрузки CPU скрипту `cpu_compare.py` дополнительно нужна библиотека `psutil`. Команды используют Python из виртуального окружения напрямую, поэтому активировать его не требуется.

### 2. Подготовьте Nginx

Если в папке `runtime\nginx-1.30.9` уже есть `nginx.exe`, перейдите к проверке. Следующие команды используют архив из комплекта стенда, если он есть, или скачивают ту же сборку с [официального сайта Nginx](https://nginx.org/en/download.html).

```powershell
$archive = ".\vendor\nginx-1.30.9.zip"
if (-not (Test-Path -LiteralPath $archive)) {
    $archive = Join-Path $env:TEMP "nginx-1.30.9.zip"
    Invoke-WebRequest -UseBasicParsing -Uri "https://nginx.org/download/nginx-1.30.9.zip" -OutFile $archive
}
Expand-Archive -LiteralPath $archive -DestinationPath .\runtime
```

Проверьте установку. Первая команда выведет версию Nginx. Вторая покажет, заняты ли порты стенда.

```powershell
.\runtime\nginx-1.30.9\nginx.exe -v
Get-NetTCPConnection -LocalPort 18080,18081 -State Listen -ErrorAction SilentlyContinue
```

Если вторая команда ничего не вывела, можно переходить к экспериментам. Если порты заняты, проверьте, не работает ли уже другая копия стенда.

> **Для автоматических экспериментов запускать `start_lab.py` заранее не нужно.** Каждый скрипт сам запускает нужные серверы и останавливает их после проверки. Выполняйте эксперименты по очереди. При повторном запуске CSV с теми же именами перезаписываются.

## Эксперимент 1. Проверка ограничения частоты запросов

В `nginx.conf` для маршрута `/api/status` задан лимит `60r/m` на IP-адрес без `burst`. Он соответствует среднему темпу один запрос в секунду. Если два запроса приходят с интервалом в полсекунды, Nginx может отклонить второй, даже если за минуту поступило меньше 60 запросов.

```powershell
.\.venv\Scripts\python.exe .\emulate_http_flood.py --nginx .\runtime\nginx-1.30.9\nginx.exe --csv .\curl_100.csv
```

Основная серия состоит из 99 последовательных запросов. После успешного ответа скрипт планирует следующую попытку через 0,5 секунды от начала предыдущей. При подтверждённом отказе HTTP 429 он ждёт не менее секунды с момента получения ответа и учитывает `Retry-After`, если сервер указал более долгую паузу. Сотый запрос `REC` проверяет доступ к приложению не раньше чем через 12 секунд после последнего отказа.

Обычно проверка занимает около полутора минут. Посмотреть сводку можно сразу после завершения.

```powershell
Import-Csv .\curl_100_stats.csv -Delimiter ';' -Encoding UTF8 | Format-List
```

| Файл | Что в нём проверить |
|---|---|
| `curl_100.csv` | Метка запроса, HTTP-код, решение Nginx, время до получения заголовков |
| `curl_100_stats.csv` | Итоги основной серии, контрольного запроса и всего запуска |
| `results\python-http-*\logs\edge.jsonl` | Решение Nginx по каждому запросу |
| `results\python-http-*\logs\origin.jsonl` | Запросы, которые обработал Flask |
| `results\python-http-*\logs\error.log` | Сообщения Nginx о запуске, остановке и ошибках |

В контрольном запуске из исходного комплекта Flask обработал 51 запрос, а Nginx отклонил 49. Числа могут измениться из-за фактических интервалов между запросами. Важно, чтобы все решения подтверждались журналами и запрос `REC` получил HTTP 200.

### Как найти R2 в обоих журналах

Первые восемь символов метки `X-Lab-Step` обозначают конкретный запуск. Команды ниже берут полную метку из CSV и ищут её в журналах. Это позволяет отличить R2 от R20 и от второго запроса другой серии.

```powershell
$rows = Import-Csv .\curl_100.csv -Delimiter ';' -Encoding UTF8
$step = ($rows | Where-Object { $_.'Метка X-Lab-Step' -match '-R2$' } | Select-Object -First 1).'Метка X-Lab-Step'
if (-not $step) { throw "В протоколе нет R2. Проверьте, завершилась ли первая попытка." }

$edge = Get-ChildItem .\results -Recurse -File -Filter edge.jsonl |
    Select-String -SimpleMatch $step | Select-Object -First 1
if (-not $edge) { throw "Метка из CSV не найдена в журналах Nginx." }

$edge.Path
$edge.Line | ConvertFrom-Json | Format-List
$origin = Join-Path (Split-Path $edge.Path) "origin.jsonl"
Get-Content -LiteralPath $origin -Encoding UTF8 |
    ForEach-Object { $_ | ConvertFrom-Json } |
    Where-Object { $_.step -eq $step } | Format-List
```

Для просмотра R4 замените `-R2$` на `-R4$`. Чтобы открыть весь найденный журнал, выполните `notepad.exe $edge.Path`.

| Результат | `http` | `limit` | `upstream` | Запись во Flask |
|---|---:|---|---|---|
| Приложение ответило | 200 | PASSED | 200 | Есть |
| Nginx отклонил запрос | 429 | REJECTED | Пусто | Отсутствует |

При блокировке последняя команда ничего не выведет. Само по себе отсутствие записи во Flask ещё не подтверждает блокировку. Проверьте также поля `limit` и `upstream` в журнале Nginx.

## Эксперимент 2. Загрузка процессора

В каждом режиме клиент выполняет пять серий по 1 000 запросов в четыре потока. В отличие от первого опыта, после ответа 429 клиент не делает дополнительную паузу. Всего в трёх режимах выполняется 15 000 запросов.

### 1. Прямое обращение к Flask и Nginx с лимитом

```powershell
.\.venv\Scripts\python.exe .\cpu_compare.py --mode both --nginx .\runtime\nginx-1.30.9\nginx.exe --requests 1000 --workers 4 --repeats 5 --csv .\cpu_compare.csv
```

В каждом повторе скрипт сначала обращается к Flask напрямую (`direct`), затем через Nginx с действующим ограничением (`nginx`). В `cpu_compare.csv` появятся десять строк с результатами.

### 2. Контрольный запуск через Nginx без лимита

Чтобы отдельно измерить затраты на проксирование, подготовьте копию стенда. Команды обновляют файлы в папке `control` и убирают из копии конфигурации только строку `limit_req zone=enforce;`. Основной файл `nginx.conf` остаётся без изменений.

```powershell
New-Item -ItemType Directory -Path .\control -Force | Out-Null
Copy-Item .\cpu_compare.py, .\flask_service.py -Destination .\control -Force
$config = Get-Content .\nginx.conf
$controlConfig = $config -notmatch '^\s*limit_req\s+zone=enforce;\s*$'
if ($config.Count - $controlConfig.Count -ne 1) { throw "Проверьте директиву limit_req в nginx.conf" }
$controlConfig | Set-Content .\control\nginx.conf -Encoding Ascii

.\.venv\Scripts\python.exe .\control\cpu_compare.py --mode nginx --nginx .\runtime\nginx-1.30.9\nginx.exe --requests 1000 --workers 4 --repeats 5 --csv .\control.csv
```

### 3. Сравнение результатов

В обоих CSV разделителем служит точка с запятой, а десятичным разделителем — запятая. Сводка каждого режима выводится в консоль. Для просмотра всех запусков выполните команды ниже.

```powershell
Import-Csv .\cpu_compare.csv -Delimiter ';' -Encoding UTF8 |
    Format-Table repeat, mode, http200, http429, other, reached_flask, flask_cpu_pct, nginx_cpu_pct
Import-Csv .\control.csv -Delimiter ';' -Encoding UTF8 |
    Format-Table repeat, mode, http200, http429, other, reached_flask, flask_cpu_pct, nginx_cpu_pct
```

| Режим | Где смотреть | Что показывает |
|---|---|---|
| Напрямую к Flask | `cpu_compare.csv`, строки `direct` | Затраты приложения без прокси |
| Nginx без лимита | `control.csv`, строки `nginx` | Затраты на передачу всех запросов через прокси |
| Nginx с лимитом | `cpu_compare.csv`, строки `nginx` | Общая нагрузка при отклонении части запросов |

Сначала убедитесь, что `other` равен нулю, а `reached_flask` совпадает с `http200`. В двух режимах без ограничений все 1 000 запросов каждой серии должны дойти до приложения.

Для каждого запуска сложите `flask_cpu_pct` и `nginx_cpu_pct`, затем найдите среднее по пяти повторам одного режима. За 100 % принята полная загрузка одного логического ядра. Скрипт учитывает процессорное время серверов и их дочерних процессов. Затраты клиента и cURL в расчёт не входят.

Поля `flask_cpu_s` и `nginx_cpu_s` содержат процессорное время в секундах. В короткой серии значение может округлиться до нуля. По полю `reached_flask` можно проверить, сколько запросов фактически обработало приложение. Показатель `rps` включает ответы 429, поэтому по нему нельзя оценивать пропускную способность Flask.

Скрипт `cpu_compare.py` удаляет временные каталоги с журналами после каждой серии. Для анализа сохраните оба CSV.

## Дополнительно. Модель без сетевых запросов

Для проверки логики ограничителя без запуска серверов выполните команду из папки проекта.

```powershell
.\.venv\Scripts\python.exe .\emulate_http_flood.py --model --csv .\model.csv
```

Скрипт моделирует 240 секунд работы с тремя обычными клиентами и всплеском активности от 12 условных источников. В `model.csv` для каждой секунды указано, сколько запросов модель допускает и отклоняет. Эти расчёты не измеряют производительность Nginx или Flask.

## Ручная проверка стенда

Этот режим удобен, если нужно отправить отдельный запрос и проследить его по журналам. В первом окне PowerShell запустите серверы.

```powershell
.\.venv\Scripts\python.exe .\start_lab.py --nginx .\runtime\nginx-1.30.9\nginx.exe
```

Во втором окне выполните запросы.

```powershell
curl.exe -i http://127.0.0.1:18080/health
curl.exe -i http://127.0.0.1:18081/status
curl.exe -i -H "X-Lab-Step: manual-1" http://127.0.0.1:18080/api/status
```

Nginx отвечает на `/health` строкой `gateway ready`. Flask возвращает JSON с полем `state`, равным `ready`. Каталог текущего запуска указан в первом окне после слов «Каталог запуска». Для просмотра новых записей во втором окне можно выполнить следующие команды.

```powershell
$run = Read-Host "Вставьте полный путь к каталогу запуска без кавычек"
Get-Content -LiteralPath (Join-Path $run "logs\edge.jsonl") -Tail 10 -Wait
```

Нажмите `Ctrl+C` во втором окне, чтобы прекратить просмотр, и в первом окне, чтобы остановить стенд.

## Устранение неполадок

| Проблема | Что проверить |
|---|---|
| PowerShell сообщает `BadExpression` после `& $py` | Используйте полный вызов из примеров выше с путём `.\.venv\Scripts\python.exe`. Переменные из другого окна PowerShell могут быть недоступны. |
| Не найден `nginx.exe` | Выполните `Test-Path .\runtime\nginx-1.30.9\nginx.exe`. Если результат `False`, проверьте путь после распаковки. |
| `ModuleNotFoundError: No module named 'psutil'` | Установите зависимости командой из шага 1 в том же виртуальном окружении. |
| Пришёл HTTP 200, но скрипт пишет «Не подтверждено» | Проверьте, не запущен ли другой экземпляр стенда. Сравните префикс метки в CSV с записями в каталоге текущего запуска. Проверьте `logs\error.log`. |
| В первом эксперименте нужно использовать уже запущенный стенд | Вместо `--nginx` передайте `--logs` с полным путём к папке `logs` этого запуска. Не запускайте второй экземпляр на тех же портах. |
| После изменения конфигурации поведение не изменилось | Перезапустите стенд. При старте он копирует `nginx.conf` в каталог конкретного запуска. |
