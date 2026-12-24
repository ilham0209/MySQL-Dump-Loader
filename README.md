# MySQL Dump Loader

A local web page that loads the 5 monthly SQL dump files into a MySQL schema, one phase at a time:

1. DROP TABLE  2. CREATE TABLE  3. LOCK TABLES  4. INSERT (5 INSERT lines per batch)  5. UNLOCK TABLES
6. VERIFY (row count in the database = rows in the file)  7. `ALTER TABLE <table> ADD COLUMN <marker column> int(11)`

The 6-table `COUNT(*)` is shown before the first DROP and again after all 5 tables are done.

## Folder layout

    mysql-dump-loader/
      backend/    engine.py (the loading engine), server.py (local web server), cli.py (command-line backup)
      frontend/   index.html, style.css, app.js (the page you see)
      .env        connection settings (private)
      Start.bat   double-click to run

## Set up (once)

1. Install Python 3.9 or newer from python.org. Tick "Add Python to PATH".
2. Check `.env` (host, user, password). It is already filled in. Keep this file private.
3. Check the four `LOADER_` settings in `.env` (see `.env.example`):
   - `LOADER_TABLES=customers,products,orders`: the tables the dump files are allowed to load, in display order.
   - `LOADER_COUNT_ONLY_TABLES=stores`: extra tables that are counted before and after the load but never changed.
   - `LOADER_PRODUCTION_SCHEMAS=shop_live`: schemas shown in red as production on the page.
   - `LOADER_MARKER_COLUMN=is_migrated`: the column added to each loaded table in the ALTER step.

   Separate several names with commas.
4. Double-click `Start.bat`. The first time it installs what it needs (about a minute, needs internet).

## Every month

1. Connect to a network that can reach the database server.
2. Double-click `Start.bat`. Your browser opens the page. Keep the black window open.
3. **Connect**, then **choose the schema** from the list. Use a test schema first.
4. **Drag the 5 files** onto the page (`.gz` or `.sql`, no need to extract). Each file gets a card showing its table,
   rows, dump date and fingerprint. Check them.
5. **Review** shows rows now in the schema vs rows in the new files, and any warnings.
6. Click **Start load**, read the confirmation (schema name in large text, red for a production schema), and confirm.
7. Watch the **Action Output**. When done, check the Summary: every table must say OK.

## If something stops

- Click **Stop after current batch** at any time. The lock is released.
- Network drop: the tool reconnects up to 3 times by itself, re-locks, and continues from the right INSERT line.
- Error, stop, or closed window: restart `Start.bat`, drop the same 5 files, choose the same schema, and click **Resume**.
  Resume never drops a table that is partly loaded.

## Good to know

- The ALTER step rebuilds tables that have a FULLTEXT index. On the big product table (millions of rows) this can take
  several minutes. The page says so while it waits.
- A tolerated warning: on MySQL 8, `int(11)` gives "display width is deprecated". It does not stop the load.
- Logs of every run are saved in `logs/` (the password is never written). Uploaded files are kept in `workspace/`
  and are deleted the next time `Start.bat` runs.
- The page only listens on your own computer. Each start creates a new access key in the link, so another web page
  cannot call it.
- Command-line backup: `python backend/cli.py --schema <name> file1 file2 file3 file4 file5`
