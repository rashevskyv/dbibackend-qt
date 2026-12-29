# Walkthrough

Журнал змін за версіями, найновіші зверху. Поточна версія — **2.9.25**. Усі зміни перевірені лише локально; на фізичному Switch нічого не перевірено.

## 2.9.25 — програма сама докачує NXSD

- NXSD тепер окремий проєкт з релізами: https://github.com/rashevskyv/nxsd. .NET не потрібен.
- Під час першого входу в режим SD програма качає NXSD під свою систему (близько 75 МБ) і звіряє SHA-256: `nxsd.exe` на Windows 64-біт, `nxsd` на Linux x86-64.
- Докачування йде у фоні; кнопки картки чекають на нього. Завдання з MCP теж докачують NXSD.
- Linux: програму запускають з вихідних кодів. Картку монтують драйвером ядра `vfat` або `exfat` (ядро 6.7+) від свого користувача; інакше NXSD відмовляє до запису. macOS не підтримується.
- Linux: NXSD працює в окремій сесії процесу, тож Ctrl+C чи закритий термінал не обривають запис на картку.
- Перевірка: на Linux (WSL) програма сама скачала `nxsd`, звірила суму й запустила `selftest`. Зі справжньою карткою та консоллю на Linux не перевірено.
- Файли: `src/sd_engine.py`, `src/sd_panel.py`, `src/sd_controller.py`, `src/sd_roll.py`, `tests/test_nxsd_download.py`.

## 2.9.24 — однакові назви у вікні вибору

- Варіанти з однаковою назвою отримують батьківські папки через слеш: `English/Performance (FPS)`.
- Файли: `src/release_analyzer.py`, `tests/test_release_analyzer.py`.

## 2.9.24 — архів перекладу зберігає реєстрацію автооновлень

- Аналізатор архівів бере також файли `config/kefir/folder_sync.d/*`. Раніше він їх відкидав, і Kefir Hub не показував переклад у Updater → Apps.
- Файли: `src/release_analyzer.py`, `tests/test_release_analyzer.py`.
- Перевірка: на справжньому архіві перекладу Tears of the Kingdom у пакет для консолі потрапили всі 17 файлів. На консолі не перевірено.

## 2.9.24 — оновлення гри на Switch 2 через Wi-Fi

- Нові пункти: «Tools → Send update to Switch 2 (Wi-Fi)...» і такий самий у меню файлу `.nsp` у черзі. ПК грає роль консолі-відправника («Match Version with Local Users»). Система консолі сама завантажує, перевіряє та встановлює оновлення.
- Файли: `src/update_share.py` (протокол, порти TCP 55555 і 55556), `src/update_share_dialog.py` (вікно), `tests/test_update_share.py`. Протокол перенесено з Kefir Hub (`sphaira/include/update_share.hpp`).
- Лише оригінальні оновлення `.nsp`. Ігри, DLC і `.nsz` відхиляються з поясненням. Під час передачі ПК не засинає й не переходить у гібернацію.
- Перевірка: пропозиція та відповіді збігаються байт у байт із кодом C++ Kefir Hub; передачу перевірено на підробленій консолі. На справжній консолі не перевірено.

## 2.9.24 — режим «SD card» і MCP-сервер

- **Четвертий режим «SD»** у перемикачі режимів: офлайнове встановлення `.nsp` на SD-карту з файловим emuMMC через зовнішній рушій `nxsd`. Панель режиму: вибір карти (диски й «Browse folder…», остання карта запам'ятовується), «Read card» (список встановлених ігор: назва, title id, версія, розмір, base/update/DLC), позначка «Remove» біля гри.
- **Install to card** перевіряє `all_ok` і результат `stage`. Код 0 від `apply` означає успіх. Прогрес враховує `ncas.written` і повторно використані NCA. Підказка про вилучення з’являється після успішного повторного читання.
- Кожна карта має окремий `nxsd/<card id>/work`. Програма читає маніфест, зберігає відкат і пропонує Restore після переривання. Під час запису вікно не закривається. Програма очищає лише каталоги з `.nxsd-work`.
- `.nsz`, `.xci`, `.xcz` лишаються в черзі з позначкою «Not supported yet»; пакет із такими файлами відхиляється до будь-якого виклику рушія.
- MCP вимкнено за замовчуванням. Сервер слухає `127.0.0.1`, перевіряє Host, відхиляє Origin та приймає лише `application/json`. Під час HTTP/FTP інструменти MCP не змінюють чергу.
- 15 інструментів: `get_status`, `list_queue`, `add_files`, `set_checked`, `clear_queue`, `set_mode`, `start`, `stop`, `get_log`, `sd_list_cards`, `sd_read_card`, `sd_install`, `sd_restore`, `sd_empty_trash`, `get_job`. Виклики, що торкаються Qt, передаються в головний потік сигналом; довгі операції повертають id завдання (`get_job`).
- Запуск USB через MCP може записати маркер MTP. Він потребує того самого дозволу, що й запис на карту. Відкидання відкату та примусове відновлення завжди потребують окремого підтвердження у вікні.
- Виправлено попутно: `on_mode_switched` трактував рядок режиму як булеве значення, тому підписи й кнопка старту в режимі FTP були від HTTP.
- Файли: `src/sd_engine.py` (адаптер CLI рушія), `src/sd_controller.py` (завдання, потоки), `src/sd_panel.py` (панель і зв'язок із чергою), `src/mcp_server.py`, `src/mcp_tools.py`, `tests/fake_nxsd.py` (підроблений рушій).
- Windows, Qt offscreen. Пройшли 215 тестів. Для `tests/test_nxsd_integration.py` потрібні `NXSD_EXE`, `NXSD_TEST_CARD` (окрема копія карти в каталозі), `NXSD_TEST_KEYS`, `NXSD_TEST_NSP`. Сценарій перевірено на тестовому рушії. Справжній рушій та фізичну карту не перевірено.

## 2.9.23 — галочка гібернації знімається, коли людина повернулася

- Раніше «Hibernate PC when idle» лишалася відміченою назавжди, і ПК засинав знову й знову, навіть коли за ним уже чекали.
- Тепер після гібернації, яку запустила програма, рух миші або натискання клавіші знімає галочку. Перші 15 секунд після пробудження не враховуються.
- Якщо ПК прокинувся сам, галочка лишається, і програма знову пропонує гібернацію з відліком.
- Перевірка: pytest 145 passed. Справжні гібернацію та пробудження не перевірено.

## 2.9.22 — однакові імена файлів більше не блокують встановлення

- Раніше два файли з однаковим іменем (з різних папок) отримували «Name Conflict», і не встановлювався жоден.
- Тепер `src/queue_manager.py` (`recompute_conflicts`) вибирає першу наявну на диску копію в порядку черги. Ця копія встановлюється. Інші копії мають статус «⧉ Duplicate» і не надсилаються; підказка показує шлях копії, що встановлюється. Щоб надіслати іншу копію, видаліть рядок першої.
- Папка більше не показує «Conflict» через один дублікат: статус папки рахує лише копії, що надсилаються.
- `src/usb_handler.py`: при розгортанні папок перша копія імені теж виграє, а не відкидаються всі.
- Перевірка: pytest 142 passed (тести дублікатів оновлено під нове правило). На Switch не перевірено.

## 2.9.21 — лічильник «Overall» рахує готові файли

- `src/session_coordinator.py`: «Overall: X / Y files» тепер показує кількість готових файлів, а не номер файлу в роботі. Раніше після кінця сесії «21 / 21» при 20 готових виглядало як «усе встановлено».
- Причина пропуску Zelda TOTK у сесії 2026-11-17 — у Kefir Hub (виправлено в 0.14.398), не на ПК.
- Перевірка: pytest 142 passed. На Switch не перевірено.

## 2.9.20 — кеш і сейв гри з ПК; архіви перекладів у черзі

- Аналізатор розпізнає папки `SD_Cache.NNNN` (кеш-сховища гри) і папки сейвів (`Gamesave`, `Save Data`). Нові типи опцій: «Game cache» і «User save».
- Кеш іде в Hub одним файлом `<гра> - <опція> <TID>.kefir-cache.tar` з членом `.kefir/sizes`. Сейв іде файлом `... <TID>.kefir-save.tar`. Потрібен Kefir Hub 0.14.363 або новіший.
- Сейв у папці мода — додаток цього мода, типово не відмічений. Кеш і сейв без гри в релізі не відмічаються.
- Архів перекладу (`.zip`, `.7z`, `.rar`) можна додати як файл: його файли йдуть на microSD.
- Пресети: новий `presets/client.dbi` (52 рядки), попередній набір збережено в `presets/client_17games.dbi`.
- Перевірка: pytest 142 passed. client.dbi: 52 рядки, 74 файли, 226,97 ГБ. Just Dance 2025 (недокачаний): дві опції, кеш і сейв. На Switch не перевірено.

## 2.9.19 — розумне завантаження замість розумного збереження

- «Save Preset» знову зберігає звичайний список файлів.
- Новий перемикач у меню Presets: «Smart Loading (newer updates and DLC)». Типово вимкнений, стан зберігається в конфігурації.
- Коли перемикач увімкнений, завантаження групує рядки за title ID за правилами 2.9.18 (`tid`, `parts`, `prefer`).
- resume.dbi завжди завантажується точно, незалежно від перемикача.
- Перевірка: pytest 140 passed. 64.dbi і 128.dbi з перемикачем: ті самі файли, без питань (6 і 11 ігор). На Switch не перевірено.

## 2.9.18 — збереження пресета робить ігри розумними

- «Save Preset» групує рядки пакетів за title ID гри. Одна гра — один запис: `path`, `game`, `tid`, `parts`, `prefer`, `target`.
- `tid`: збіг лише з цією грою. «Bayonetta» не додає Bayonetta 2.
- `parts`: лише збережені види. Пресет тільки з апдейтом не додає базу.
- `prefer`: збережена база або репак лишаються без питань. Новіший апдейт і нові DLC з тієї самої папки додаються.
- Моди зі збереженого запису не додаються. Їх можна додати дією рядка черги.
- Без змін лишаються: файли без title ID у назві (`[B+U].nsp`), ігри з незазначеним рядком, папки релізів, ігри на двох дисках. resume.dbi зберігає точний список.
- Перевірка: pytest 140 passed. 64.dbi і 128.dbi: завантаження → збереження → завантаження дає ті самі файли без питань (6 і 11 розумних записів). На Switch не перевірено.

## 2.9.17 — розумні пресети

- Новий запис у `files`: `{"path": "<папка бібліотеки>", "game": "<назва>"}`. Програма бере всі файли гри з цієї папки.
- Збіг за назвою файлу або папки (регістр і розділові знаки не враховуються) та за title ID знайдених пакетів.
- Типово: база, найновіший апдейт, усі DLC. Репак (`REPACK`, `B+U`) замінює базу й апдейти; репак з `DLC` у назві замінює й DLC.
- Кілька баз або репаків: діалог вибору. Апдейт з мовою або `mod` у тегах, або два апдейти однієї версії: діалог вибору апдейта. Папки модів і перекладів: діалог релізу.
- Коротка назва збігається з усіма іграми, що її містять: «Bayonetta» додає 1, 2, 3 та Origins.
- Гра в черзі — рядок-папка з назвою гри. Вибір зберігається в пресеті та resume.dbi і не питається повторно.
- Перевірка: pytest 138 passed; сухий прогін на G:\games (Animal Crossing, Mario Kart, Alan Wake, Bayonetta 2, Kingdom Rush). На Switch не перевірено.

## 2.9.15 — автоматична зупинка після USB-встановлення

- Kefir Hub завершує DBI-сесію після останніх результатів, до очікування на екрані підсумку.
- Бекенд зберігає USBHandler до сигналу `finished`. Зміна режиму доступна після звільнення USB.
- Ручний та автоматичний запуск вимикають повторний автозапуск на тому самому підключенні.
- Результати сесії зберігаються. Повторне встановлення потребує нового запуску сервера.
- Luna: реалізація. Sol: незалежна перевірка, APPROVED. WSL: повний pytest бекенда — 134 passed; одне попередження `qt_api` без pytest-qt.
- Hub: quick host suite пройшов; повний suite зупинився на відомих відсутніх перекладах (262 ключі у 24 мовах). NRO не зібрано за політикою Hub. EN/UK документація зібрана, 0 невідомих UI-назв.
- Switch: перевірити вимкнення сервера при відкритому підсумку, зміну режиму, скасування та нову сесію без повторного автозапуску.

## 2.9.14 — ширина стовпця керування чергою

- Після побудови черги лівий стовпець розширюється під прапорці, маркери перетягування та відступи вкладених рядків.
- Пакування tar та інші стовпці не змінено.
- Перевірка Sol: геометрія вкладених рядків, клік прапорця, заголовок і 17 тестів черги пройшли у Windows (Qt offscreen). WSL не має PyQt6. Після видалення папки стовпець зберігає набуту ширину.

## 2.9.13 — release dialog: no Add while the choice cannot be installed

- "Add"/"Save" is off while two ticked mods of one game need different updates or a ticked option is still downloading (rule 4 of the plan); its tooltip says why. A mod for another title ID stays a warning.
- Checked on the console with Kefir Hub 0.14.100–0.14.102 over USB: DKC (3 stubs + 3 port bundles, 6/6), Phoenix Wright zip mod (201 MB, 460 files extracted), Pokemon S/V mod bundles (1049 files per game, ~50 files/s), Backpack Hero base + v6, then the mod with its v2 (v6 replaced, mod files written).
- Verification: pytest 133 passed.

## 2.9.12 — bundle rows target the microSD

- A release's microSD bundle row gets the "SD Card" target, so the Hub's queue plan books its size on the microSD.
- Verification: pytest 133 passed.

## 2.9.11 — microSD files of a release go as one tar per option

- **Bundles:** each chosen port, port-files or mod option becomes one queue row `<game> - <option>.kefir-sd.tar` after the game's packages. The tar is made on the fly from the release (`src/release_bundle.py`, `BundlePath`): loose files are members at their microSD path; an archive goes as is under `.kefir/`, after a `.kefir/rules` member with prefix rules (archive path → microSD path, never an empty prefix, so the archive's readme stays out). Nothing is copied on the PC; PAX headers keep long and Cyrillic names.
- **USB:** `FILE_RANGE` opens queue paths with `Path.open`, so a bundle serves its tar. HTTP and FTP modes drop bundles.
- **Needs Kefir Hub 0.14.100+.** An older Hub fails the analysis of a bundle row and goes on with the queue.
- Verification: pytest 133 passed (new `test_release_bundle.py`: tar read back in random chunk sizes, rules). Not checked on the console yet.

## 2.9.10 — release dialog: choose ports, translations and mods per game

- **Add dialog:** a dropped folder with ports, port files or mods opens "Choose what to install" instead of the folder-mode question: one block per game, a tick box per option, pre-ticked by `default_choice` in the PC's UI language. Shared ports (Donkey Kong Country `switch/dkc1..3`) are all ticked; the user unticks. Ticking an add-on ticks its mod; unticking a mod drops its add-ons. Conflicts (two mods that need different updates, a mod for another title ID) are shown under the list. "Only packages" adds the folder the old way. A folder with only packages still gets the old question.
- **Queue row:** the folder holds the packages the choice needs (a mod's own update replaces the newer one). "Choose What to Install..." in the row's menu changes it until a package of the folder starts.
- **Presets and resume:** `releases` maps each release folder to its choice per title ID; on load the folder is analysed again and unknown keys are dropped.
- **Analyser:** an option named "Update"/"Updated" (Simpsons "Homebrew Update (v0.6.1)") is ticked and copied after the port files; before, the older English archive dropped it.
- Not yet: the files for the microSD are not sent (phase 3). The log shows how many there would be.
- Verification: pytest 131 passed (new `test_release_choice.py`, `test_release_queue.py`). Dialog rendered for 13 real releases. Scan of 129 releases: only Simpsons changed.

## 2.9.9 — analyser: mod add-ons, file replacements, homebrew stubs

- **Add-ons:** a mod in a folder below another mod (Phoenix Wright "Addon - ...") gets `parent`. Add-ons are off by default, are copied after their mod, and `plan()` reports an add-on chosen without its mod.
- **Replacement files:** an archive of bare files whose names match files of the mod beside it is an add-on that replaces them (DQ XI `better_russian_font_pakchunk0-Switch_p.pak_duckbill.zip` → the mod's `romfs/JackGame/Content/Paks/pakchunk0-Switch_p.pak`). Before, it was skipped as an unknown layout.
- **Homebrew stub TIDs:** a title ID ending outside 000/800/001–7FF is a base (Simpsons Russian stub `...6d99` was read as a DLC).
- **Port files named "... Mod"** (Simpsons voice mods) follow the mod rule: on only when there is one.
- **Ports:** an `.nro` counts only under `switch/`; the `.nro` modules in Yakuza Kiwami's romfs made its mod a port.
- **Several ports in one `switch/`** (Donkey Kong Country 1–3): one shared option per `switch/<port>/` folder.
- Verification: pytest 121 passed. Scan of 113 releases: only the cases above changed.

## 2.9.8 — analyser defaults: mismatched and downloading mods

- A lone mod made for a title ID that is not in the release is no longer chosen by default; `plan()` reports it as a conflict to confirm. A chosen option with a file still downloading is a conflict too.
- A file still downloading marks only its own folder unit. Before, a `.!qB` at the release root marked every root-level option (port data, `switch.7z`) as incomplete.
- Verification: pytest 119 passed (2 new tests). Scan of 113 releases: the only change is Metroid Prime's mod, now marked incomplete.

## 2.9.7 — release analyser (phase 1 of smart release install)

- **New `src/release_analyzer.py`** (pure logic, no Qt, not wired into the UI yet): reads a dropped folder or archive and finds games (base, updates, DLC joined by the title ID in the file name), ports (NRO folders, `switch/` trees), port data (`switch.7z`, `English version/`, `Russian ROM.7z`), LayeredFS mods (`atmosphere/contents|titles/<TID>`, bare `<TID>/romfs`), and what to skip (emulators, firmware, keys, `.exe`, unfinished downloads, unknown archives).
- **Mod update rule:** an update NSP in a mod folder belongs to that mod and to add-on mods below it. With the mod chosen, `plan()` installs that update instead of the release's newer one; two chosen mods that need different updates are a conflict.
- **Defaults (`default_choice`)**, used by MTP later and to pre-tick the dialog: port files without a language, plus the UI language, else English; a port's only data is kept even in another language; "Optional" archives are off; a mod is on only when the game has exactly one.
- Archives are listed with 7-Zip (`7z l -slt`); without 7-Zip they are reported as unreadable.
- CLI for checking real releases: `python -m src.release_analyzer <folder>` (`HUB_LANG=uk|ru|en`).
- Verification: pytest 118 passed (21 new in `tests/test_release_analyzer.py`, layouts copied from real releases). All 113 releases in `D:\Downloads\switch` scanned with no error; open cases: Donkey Kong Country Trilogy (3 ports in one `switch/`) goes to shared files, Dragon Quest XI font `.pak` zip has no SD path.

## 2.9.6 — overall total ignores header reads of unticked files

- `src/usb_handler.py`: the console reads headers of every listed file to plan the queue; reads of unticked files no longer add to the overall install total. Test: `tests/test_usb_range.py::test_header_read_of_unticked_file_keeps_overall_total`.

## 2.9.5 — install queue: drag rows, sort by column header

- **Row drag (`src/widgets.py`, `src/tree_item_builder.py`):** press and move on a queue row (name, size, target, status or path cell) and the row moves to the drop point. The drag handle still works. Rows that are installing or done, and conflict rows, do not drag. Ctrl or Shift click keeps the normal selection. A small move under the drag threshold stays a click and does not start a rubber-band selection.
- **Drop line:** a blue line marks where the dragged row lands. It hides after drop or cancel.
- **Header sort (`src/file_operations.py`, `src/ui_manager.py`, `src/queue_manager.py`, `src/queue_reorder.py`):** click Name, Size, Target, Status or Path to sort the install queue. Click again to reverse. Installing and installed rows keep their places. Folder children sort inside their folder. A running USB session gets the new order. The select-all column does not sort.
- **Fix:** the drag handle set no MIME data, so `QDrag.exec()` returned at once and nothing moved.
- **Removed:** the tree's own automatic sort (`FileTreeWidgetItem.__lt__`). The tree order is the install queue.
- Verification: pytest 96 passed (88 before; 8 new in `tests/test_sort_and_drag_handle.py`, mouse events sent to the tree viewport). exe built with PyInstaller (`dbibackend.spec`), bundled `src` checked for the new code; not launched on this PC (a 2.9.4 instance was running). On the PC with a real mouse: drag a row by its name, click each header twice, check Set as Next.

## 2.9.4 — проекція накопичувачів Sphaira, живий план черги, звіт сесії та відновлення

- **3 метрики сховища як у Sphaira (`src/storage_widget.py`):** під час передачі/встановлення замість одного лише `+focus` тепер відображаються всі три метрики одночасно у форматі Sphaira: `+<written> / <package_size> / <free_space>` (наприклад, `+128.8 MB / 162.5 MB / 7.4 GB`). У спокійному стані відображається обсяг вільного місця. Ширину лейбла значення тепер розраховує `QFontMetrics.horizontalAdvance`, що виключає накладання або обрізання тексту, а мінімальну ширину віджета встановлено у 280 пікселів.
- **Дія "Set as Next in Queue" у контекстному меню (`src/main_window.py`, `src/queue_manager.py`, `src/queue_reorder.py`, `src/file_operations.py`):** у контекстне меню кожної гри та папки додано пункт `Set as Next in Queue` («поставити наступним в чергу»). Вибрані елементи акуратно переміщуються безпосередньо після активних та завершених ігор із захистом активного префіксу, автоматично оновлюють UI та надсилають оновлений список у живу USB-чергу SPHQ.
- **Синхронізація плану черги та проекція накопичувачів (`src/dbi_protocol.py`, `src/session_coordinator.py`, `src/storage_widget.py`):** додано обробку `CMD_ID_QUEUE_PLAN`. Консоль надсилає свій розрахований план черги (вибір, реальний накопичувач для Auto-пакунків, фактичний розмір інсталяції, прапорці стану, наявність базової гри). ПК відображає реальний диск у комбобоксі (`Auto → SD` або `Auto → NAND`), синхронізує зняті на консолі галочки, а смуги сховища будують проєкцію планованого заповнення (SetStorageProjection) з підсвічуванням рядка під курсором миші. Неможливі цільові накопичувачі скидаються в Auto.
- **Закріплений плаваючий банер (`src/widgets.py`):** коли встановлюваний пакунок виходить за межі видимості при скролі довгої черги, вгорі таблиці відображається закріплений банер із назвою, цільовим диском і градієнтним прогресом. Клік повертає список до активного елемента.
- **Атомарне автозбереження та відновлення сесії (`src/preset_manager.py`, `src/main_window.py`):** черга передачі атомарно фіксується у `resume.dbi`. При запуску після збою чи вимкнення пропонується продовжити незавершені файли в один клік.
- **Звіт сесії та розшифровка помилок (`src/session_report.py`, `src/session_coordinator.py`):** після сесії формується текстовий звіт у `reports/` з класифікацією встановлених/пропущених/неуспішних ігор, аналізом оновлень і DLC без базової гри та перекладом числових кодів модулів 505 (Sphaira) і Horizon зрозумілою мовою.
- **Захист автогібернації (`src/hibernation.py`, `src/main_window.py`):** перевірка активності вводу Windows (`GetLastInputInfo`). Якщо користувач за ПК, гібернація не запускає зворотний відлік без відома людини; якщо ПК вільний — 3-хвилинний відлік і миготіння в панелі завдань.
- **Політика для вже встановлених пакунків:** вибір режиму (`Console setting`, `Reinstall`, `Skip`, `Prompt`) у статусній панелі, що передається в заголовку SPHQ.

## 2.9.3 — консоль у MTP: бекенд просить Kefir Hub перейти в PC Install (USB)

- **`src/mtp_marker.py` (новий):** MTP (VID 057E / PID 201D) і USB-лінк встановлення (PID 3000) — різні USB-пристрої, тож консоль у режимі MTP не бачить USB-сервер. Коли сервер запущено (кнопкою або автостартом) і він ще чекає консоль, а консоль видно як MTP, бекенд один раз записує файл `kefir-hub.pc-install` у корінь сховища `microSD card` (або першого доступного) через Shell COM/WPD у PowerShell (`-EncodedCommand`, окремий `QThread`). Kefir Hub 0.14.038+ на цей файл питає «A PC install app is waiting. Stop MTP and open PC Install (USB)?», сам видаляє файл, зупиняє MTP і відкриває лінк; сервер підключається звичайним циклом повторів. Повторний запис лише після того, як консоль вийшла з MTP і повернулась (відповідь «No» не дає спаму). Лише Windows; у журналі — `asked Kefir Hub to switch…` або причина відмови.
- **`src/usb_driver.py`:** `switch_present(backends, pid=...)` перевіряє й інший PID; `src/server_operations.py`: рішення в `check_connection()` (кожні 2 с), 3 тести в `tests/test_mtp_marker.py`.
- Перевірено лише локально: pytest 88, запуск скрипта без консолі дає чисту відмову. На консолі: кабель у MTP, запустити USB-сервер → на консолі з'являється запит; «PC Install (USB)» → сервер підключається; «No» → MTP лишається, повторного запиту немає.

## 2.9.1 — виправлення після рев'ю 2.9.0

- `src/usb_handler.py`: поки консоль видно без драйвера, ліміт 30 спроб не витрачається — сервер не зупиняється, доки людина проходить UAC і встановлення.
- `src/usb_driver.py`: інсталятор передається в PowerShell через `-EncodedCommand`, а не шляхом до `.ps1`, тож файл не можна підмінити до запуску з правами адміністратора; лог читається як `utf-8-sig` (без BOM у тексті помилки).

## 2.9.0 — USB без Zadig

- **libusb-1.0 у комплекті** (`libusb-package`): раніше pyusb знаходив лише `libusb0.dll`, яку Zadig кладе в System32, тож на чистому ПК бекенд не мав жодного USB-бекенда.
- **`src/usb_driver.py`**: `find_and_reset_switch()` пробує спершу вбудований libusb-1.0 (WinUSB, libusbK), потім системний (libusb0). Консоль без драйвера дає `NotImplementedError` → `no_driver`; відмова в доступі в Linux (errno 13) → `no_access`.
- **Windows**: `src/install_winusb.ps1` генерує INF для вбудованого `winusb.sys`, каталог (`New-FileCatalog`), підписує його новим самопідписаним сертифікатом, довіреним лише на цьому ПК (приватний ключ видаляється одразу), і ставить пакет через `pnputil /add-driver /install`. Запуск — через UAC (`ShellExecuteEx runas`), окремий потік, помилки — у `%TEMP%\dbi-winusb-install.log`. Механізм той самий, що в Zadig/libwdi, але без WDK.
- **Коли пропонується**: при старті, якщо реєстр (`Enum\USB\VID_057E&PID_3000`) показує консоль без WinUSB/libusbK/libusb0; при підключенні, якщо libusb каже `no_driver`; вручну — Help > Install USB Driver. Наявний драйвер Zadig не чіпається.
- **Linux**: правило udev `/etc/udev/rules.d/99-nintendo-switch-dbi.rules` через `pkexec`. macOS — нічого.
- **Kefir Hub не змінено**: MS OS 2.0 дескриптори вимагають відповіді на vendor-запит до пристрою, а libnx `usb:ds` віддає застосунку лише запити до інтерфейсу.

## 2.8.5 — виправлення після аудиту 2.8.4

- `src/usb_handler.py`: `deque(maxlen=60)` обмежував вікно швидкості ~0.6–2 с замість 30 с. `maxlen` знято; додано `test_speed_window_is_time_bounded`.
- `src/ui_manager.py`: застарілий `switch_storage_label` тепер `hide()` замість шрифту 1px, що лишав піксель біля смуг.
- Тест подвійного ETA перевіряє точний рядок `ETA: 0m 51s / 6m 49s`.

## 2.8.4 — смуги сховища, ETA, Target

- **Target:** текст клітинки порожній (`setText(3, "")`), ціль зберігається в `UserRole`; QComboBox більше не накладається на текст делегата. Стрілку `::down-arrow` стилізовано в обох темах.
- **Відступи:** `QGroupBox` `padding-top: 4px; margin-top: 0.8em`, відступи шапки File Queue `(8, 4, 8, 4)`.
- **Смуги сховища:** `SwitchStorageWidget` (NAND і microSD) за `draw_storage_bar` зі Sphaira: ≤75% зелений, 75–90% бурштиновий, >90% червоний, жовтий сегмент встановлюваного пакунка.
- **ETA:** `format_sphaira_eta()` (`Xh Ym` / `Xm Ys`), подвійний ETA `файл / черга`, швидкість — ковзне вікно 30 с у `USBHandler`.

## 2.8.3 — прогрес у Target

Target не перекриває прогрес рядка. Повторний metadata FileRange не скидає Done. Унікальні USB-байти рахуються по діапазонах без подвоєння.

## 2.8.2 — керування чергою

- Move Up/Down замінено на drag handle; Alt+Up/Down діє з тим самим захистом активних і завершених рядків.
- Select-all — у заголовку таблиці, місце SD/NAND — у верхній смузі File Queue.
- Sphaira v0.13.901 опитує живу чергу між FileRange читаннями.

## 2.8.1 — автогібернація

ПК гібернується після 5 хв без обміну між Switch і сервером (раніше — при зупинці сервера, що не спрацьовувало без `CMD_ID_EXIT`).

- Активність фіксують `usb_handler.py` (заголовки DBI0 і блоки даних) та HTTP/FTP-обробники; `ServerManager` має `get_inactivity_seconds()`, `snooze_inactivity()`, `reset_inactivity()`.
- `MainWindow` перевіряє поріг 300 с щосекунди й показує 30-секундний відлік із «Cancel Hibernation»; відновлення активності скасовує відлік.
- Ручний «Stop Server» скидає таймер. Перед `shutdown /h` сервери зупиняються коректно.

## Раніше (28.09.2026)

- **Папки:** розкривні рядки, пакетний вибір режиму додавання, єдиний шлях `FileManager.ingest_paths()` для кнопок, drag-and-drop і аргументів. Однакові basename з різних шляхів — конфлікт, виключаються з передачі.
- **Рефакторинг:** `ServerManager` розділено на `server_operations.py` (сервери) і `session_coordinator.py` (стан сесії).
- **Sphaira v0.13.899:** жива USB-черга — SPHQ з порядком і ревізією, додавання/вилучення майбутніх файлів, зміна цілі, ACK ревізії.
- **Sphaira v0.13.898:** порожня черга передається маркером `::SPHQ::\n`; legacy DBI/SPHA лишаються з нульовою відповіддю.
- **Sphaira v0.13.897:** відновлено початковий List/SPHQ request (коміт `44348d50`).
