# Щоденний моніторинг та автозаміна IPTV-каналів із `iptv-org/iptv/streams`

Модуль розташовано в каталозі `IPTV/` репозиторію `K7-academ/Blogger`. Скрипт `iptv_monitor.py` щоденно перевіряє працездатність HLS-посилань на статичних сторінках блогу `https://iptv-in-ukraine.blogspot.com/` (**LIVE SPORT** та **LIVE MUSIC**), моніторить актуальний каталог [iptv-org/iptv/streams](https://github.com/iptv-org/iptv/tree/master/streams) та автоматично замінює неробочі атрибути `data-url` на перевірені робочі через **Google Blogger API v3 (`pages.patch`)**.

## Структура файлів у репозиторії

- `IPTV/iptv_monitor.py` — основний скрипт перевірки потоків, пошуку й ранжування замін за найкращою якістю зображення (роздільна здатність, бітрейт, частота кадрів, ABR) та оновлення сторінок Blogger.
- `IPTV/channels_config.json` — конфігурація блогу (`blog_id: 6766332536905408929`), обох сторінок (`page_id`), параметрів перевірки й ранжування (`max_candidates_to_probe`, `candidate_probe_workers`), відповідностей `tvg-id`/синонімів, резервних джерел `fallback_urls`, автододавання нових каналів (`auto_add`, `insert_after`) для всіх каналів обох сторінок та списку файлів `streams/*.m3u` (підтримується режим `["ALL"]` для індексації всього каталогу).
- `IPTV/requirements.txt` — залежності Python 3.12+.
- `IPTV/last_run_report.json` — звіт останнього прогону моніторингу.
- `.github/workflows/iptv_monitor.yml` — щоденне завдання GitHub Actions (`cron: '17 4 * * *'`, `working-directory: IPTV`).

## Локальний тестовий запуск (без змін у Blogger)

```bash
cd IPTV
pip install -r requirements.txt
python iptv_monitor.py --dry-run
```

## Робота в GitHub Actions

1. Використовується секрет репозиторію **`TOKEN_JSON`** (OAuth 2.0 із областю доступу `https://www.googleapis.com/auth/blogger` для облікового запису, що має права адміністрування блогу `6766332536905408929`).
2. За замовчуванням робочий процес запускається щоденно о **04:17 UTC**, а також доступний для ручного запуску на вкладці **Actions → Daily IPTV Channels Monitor → Run workflow**.
3. Кореневий `.gitignore` дозволяє відстежувати `IPTV/channels_config.json` та `IPTV/last_run_report.json`, водночас надійно ігноруючи `token.json` та `credentials.json`.
