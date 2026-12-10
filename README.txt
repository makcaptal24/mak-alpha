MAK ALPHA - Fundamental Rebalance Dashboard
MAK Capital | Growing Wealth Together
Mandarr A Kashikar
==========================================================

WHAT YOU GET
  output\MAK_Alpha_Dashboard.html       the dashboard (open in any browser, works offline)
  output\MAK_Alpha_Scores_<date>.xlsx   Performance, Holdings, Closed Trades, Recent Actions, Ranked Universe, Rejected
  state\trade_log.csv                   every BUY and EXIT the models have ever made

ONE-CLICK SETUP (Windows)
  1. Unzip this folder anywhere (Extract All).
  2. Double-click  SETUP.bat  and keep the window open. It does everything by itself:
       - checks Python (installs it automatically if missing; if so, close the window and
         double-click SETUP.bat once more)
       - installs the required libraries
       - runs a quick self-test on demo data
       - creates the daily schedule: Monday-Friday 7:30 PM (if the PC was off at that time, it runs
         as soon as the PC is on again; the PC is kept awake while a run is going)
       - starts the FIRST real run (1 to 3 hours the first time) and then opens the dashboard
  3. That is all. Every weekday evening the dashboard now updates itself. Open
         output\MAK_Alpha_Dashboard.html
     If a run stops for any reason (internet, Yahoo throttling) the next run resumes where it stopped,
     and the daily task retries up to 3 times. Two runs can never overlap.
  The only thing that cannot be automated is the Screener.in export (Screener forbids bots): once a
  month click Export on screener.in and leave the file in Downloads - the script picks it up. The
  dashboard shows a yellow note when the Screener data is more than 35 days old or missing.
  To stop the schedule: double-click UNINSTALL_SCHEDULE.bat.
  For a preview with fake data: py mak_alpha_dashboard.py --demo
  Problems? Check run_log.txt (daily runs) or setup_log.txt (self-test) and send me the last lines.

THE TRADING RULES OF THE MODEL PORTFOLIOS
  ENTRY  - only on rebalance days. The best-ranked eligible stocks fill the empty slots, an equal
           rupee amount per slot (portfolio value / number of stocks), sector cap 20% of slots.
  EXIT   - any day, as soon as one of these happens (checked on the EOD close):
             1. Stop-loss: close is 20% or more below the entry price
             2. The stock fails a kill-filter (ROCE, debt, cash flow, loss year, pledge, liquidity,
                or ASM / GSM / 2% or 5% price band)
             3. Its score falls below 50
             4. Its rank slips beyond N x 2 (Top 10: beyond rank 20)
           An exited slot stays in CASH until the next rebalance day. A stock that was exited is not
           bought again for 90 days.
  If a stock only fails because Yahoo returned too little data that day, it is NOT sold - it is
  shown with a "Review" alert instead, so one bad download cannot trigger exits.
  Fills are assumed at the EOD close. In real life you would trade the next morning.
  A cost of 0.1% is deducted on every buy and every sell.

FLEXIBLE PORTFOLIO SIZE AND REBALANCE FREQUENCY
  Defaults: Top 5, 10, 15, 20 and 25 stocks; weekly, monthly and quarterly rebalancing.
  That is 15 model portfolios running side by side, each with its own cash, holdings and history.
  Change them in CONFIG at the top of mak_alpha_dashboard.py (PORTFOLIO_SIZES, FREQUENCIES), or on the
  command line:
         py mak_alpha_dashboard.py --sizes 5,10,12,30 --freqs monthly,quarterly
  Frequencies: weekly (every Monday - first trading day of the week), fortnightly (14 days), monthly (new calendar month),
  quarterly (new calendar quarter). A new size or frequency starts as a fresh model on the day you add it.
  Capital per model is Rs 25,00,000 (INITIAL_CAPITAL; or --capital 1000000 for new models).
  Set START_IMMEDIATELY = False if a new model should wait in cash for its first rebalance day.

RETURN AND DRAWDOWN TABLE (Rs and %)
  The dashboard shows, for every model: value, return in Rs and %, realised and unrealised P&L,
  maximum drawdown in Rs and %, current drawdown in Rs and %, and the Nifty 500 return since the
  model started. Click a row to open that model's equity curve, holdings, trade log and closed trades.
  Drawdown = fall from the model's highest value so far.
  These are LIVE-FORWARD results from the day each model starts. There is no historical backtest,
  because point-in-time fundamentals are not available from free sources and a backtest on today's
  numbers would be misleading. The demo file shows simulated history only to preview the layout.

THE SCORE (0-100) AND THE KILL FILTERS
  Edit everything in the CONFIG block at the top of mak_alpha_dashboard.py (open in IDLE).
  Score (standard stocks): Quality 30, Growth 25, Cash flow 20, Valuation 20, Ownership 5.
  BFSI and cyclical stocks have their own parameters.
  BUY BAR: a stock needs a score of 65 or more to be bought (ENTRY_MIN_SCORE). It is sold only when
  the score falls below 50 (EXIT_MIN_SCORE), so there is a buffer. If too few stocks qualify, the
  empty slots stay in cash - this is normal for a strict screen, especially for Top 20 / Top 25.
  KILL FILTERS - failing any ONE makes a stock not eligible, whatever its score:
                          standard    cyclical    BFSI
    avg ROCE (ROE bfsi)    15%         10%         12%
    debt / equity          1.0         1.0         -
    interest cover         4x          3x          -
    CFO / PAT              0.80        0.65        -
    promoter pledge        10%         10%         10%
    PEG (PE / profit CAGR) below 2     below 2     below 2
    sales growth (CAGR)    10%         5%          10%
    profit growth (CAGR)   12%         8%          12%
    EPS growth (CAGR)      10%         5%          10%
    latest year            sales, profit and EPS must all be UP   (standard and BFSI)
    operating cash flow    never negative AND rising              (standard; cyclical: never negative)
    loss-making year       not allowed (standard and BFSI)
    Piotroski F-score      above 6 (7 or more) - read from the Screener export column "Piotroski score";
                           skipped if no Screener file is loaded; not applied to banks / NBFCs
  GROWTH / NEW-AGE TRACK (4th track): a normal-business stock whose sales CAGR is 25% or more AND that has a
  PE above 40, no PE, or a loss in the last years is judged on this track instead (banks and cyclicals keep theirs).
    - valuation: PEG below 2, OR (for loss-makers) EV/Sales divided by the sales-growth-% below 0.30
    - sales growth 25%+ and up in the latest year; profit improving; operating margin improving
    - operating cash flow improving (it may still be negative)
    - debt/equity up to 0.5, or net cash; loss-makers need cash for 2+ years of cash burn
    - pledge 5% or less; Piotroski 5 or more (instead of 7)
    - a portfolio can hold at most 30% of its slots in growth stocks (Top 5 = 1 stock, Top 10 = 3, Top 20 = 6)
  All numbers are at the top of the script (GROWTH_* settings and the "growth" rows in FILTERS / RULES).
  "Rising" cash flow = the latest year is higher than the oldest year, with at most one down-year.
  Banks / NBFCs skip the cash-flow rules because their operating cash flow is not meaningful.
  If a number cannot be worked out from the data, that one test is skipped (not counted as a fail),
  but with less than 70% score coverage a stock is "Insufficient fundamental data" and cannot enter.
  Yahoo gives only about 4 years, so growth is measured over 3 years. Adding the Screener export
  (10-year averages, pledge, promoter holding) makes ROCE, ROE, sales and profit growth far more reliable.
  Every threshold can be changed in the FILTERS block in CONFIG.

EXCHANGE SURVEILLANCE FILTER (ASM / GSM / 2% and 5% price bands)
  - A stock under NSE's ASM (any stage), under GSM (any stage), or restricted to a 2% or 5% price
    band is EXCLUDED from entry, and a holding that gets pulled in is EXITED on the next daily run.
  - Every daily run reads NSE's price-band list and surveillance (ASM/GSM) indicator file automatically.
    The last good list is kept and reused if NSE is unreachable.
  - SAFETY NET: if a list could not be loaded, or is more than 3 days old, a yellow banner appears at
    the top of the dashboard saying which filter is NOT (fully) applied. Do not ignore that banner.
  - If NSE blocks the automatic download, download the lists from the NSE website (Reports > ASM,
    GSM, and Daily Price Bands > Complete List of Price Bands) and save them as CSV files in the
    "surveillance" folder: asm.csv, gsm.csv (a "Symbol" column) and bands.csv (columns "Symbol" and
    "Band"). They are merged on the next run. If the banner keeps showing after a successful
    download, send me the error line from run_log.txt.
  - Rules can be changed in CONFIG: EXCLUDE_ASM, EXCLUDE_GSM, SURV_EXCLUDE_BANDS.

DATA SOURCES AND HONEST LIMITS
  - NSE equity list and Yahoo Finance (via the yfinance library) for EOD prices and annual statements.
    Yahoo gives about 4 years of annual data for Indian companies, so ROCE and growth are on a
    3-4 year window and promoter pledge is not available from it.
  - To strengthen this (10-year average ROCE/ROE, pledge, promoter holding), export your screen
    from Screener.in as Excel/CSV, INCLUDING the column "NSE Code", and drop the file into the
    screener_export folder. The latest file is merged automatically on every run.
    SEMI-AUTO: you can skip the copying. Just click Export on Screener and leave the file in your
    Downloads folder. On the next run the script finds it (any .xlsx/.csv with an "NSE Code" column,
    saved in the last 45 days), copies it into screener_export and uses it. Do this once a month
    or after each results season.
    Useful columns: NSE Code, Pledged percentage, Promoter holding, Average return on capital
    employed 10Years / 5Years / 3Years, Average return on equity 10Years / 5Years / 3Years,
    Debt to equity, Interest Coverage Ratio, Sales growth 5Years, Profit growth 5Years.
  - The NSE surveillance and price-band downloads are built from NSE's published file layouts but
    could not be tested against live NSE from where I built this - the banner tells you if they fail.
  - Yahoo is an unofficial source: occasional gaps or wrong figures are possible, and it may throttle.
    The script retries and caches. Always confirm the final names with a full MAK Scan.
  - Banks / NBFCs: asset quality (GNPA, NNPA, CAR) is not in the data - check it by hand.
  - Update G_SEC_YIELD in CONFIG when the 10-year yield moves.

COMMAND OPTIONS
  py mak_alpha_dashboard.py                      full daily run
  py mak_alpha_dashboard.py --no-fetch           re-score from saved data (seconds)
  py mak_alpha_dashboard.py --force-rebalance    treat today as a rebalance day for all models
  py mak_alpha_dashboard.py --sizes 5,10,15      choose portfolio sizes
  py mak_alpha_dashboard.py --freqs weekly,monthly,quarterly
  py mak_alpha_dashboard.py --capital 1000000    capital per new model
  py mak_alpha_dashboard.py --demo               synthetic preview with simulated history (never mixes with real state)

To start all models afresh, delete the "state" folder.

Educational model-portfolio output from a rules-based fundamental screen. Not a recommendation
to buy or sell any security. Please do your own research.

----------------------------------------------------------
OPTIONAL: RUN IN THE CLOUD ON GITHUB (PC can stay off)
----------------------------------------------------------
  The folder .github/workflows/mak_alpha.yml runs the whole thing on GitHub every weekday at 7:30 PM IST
  and publishes the dashboard as a web page (GitHub Pages).
  1. Create a new repository (e.g. "mak-alpha") and upload everything in this folder to it, including the
     hidden-looking folder .github.
  2. Repository Settings > Pages > Source: "Deploy from a branch", Branch: main, Folder: /docs.
     (Free GitHub accounts need a PUBLIC repository for Pages. A private repo works too, but then the
     dashboard is only available as the Excel file under Actions > the run > Artifacts.)
  3. Actions tab > "MAK Alpha daily update" > Run workflow, to start the first run. The first run can
     take several hours and may need 2-3 days of runs to finish all the stocks; it resumes by itself.
  4. Screener export in the cloud: upload the file into the folder screener_export (Add file > Upload files)
     and put the date in the file name, e.g. screener_2026-12-01.xlsx.
  5. Caution: GitHub's servers share IP addresses, and Yahoo or NSE sometimes refuse them. If a run shows
     many download errors, or the yellow surveillance banner stays on, keep the PC version as the main one.
