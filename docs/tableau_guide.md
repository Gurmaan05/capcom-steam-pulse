# Building the Tableau Public dashboard

This guide builds one dashboard with six views from the four CSVs in `data/exports/`. Menu names can
differ slightly between Tableau versions. Where they do, the right-click menus on the pills usually have the option.

| View | CSV | Question |
|---|---|---|
| Scorecard | `game_summary.csv` | Who's playing right now, and how is each game trending? |
| Player trend | `hourly_players.csv` | How do player counts move hour to hour? |
| When people play | `hourly_players.csv` | Which hours and weekdays are busiest (Pacific time)? |
| Do sales move players? | `daily_game_metrics.csv` | Do discounts line up with player spikes? |
| Review sentiment | `review_history.csv` | How has each game's reception changed over its life? |
| Launch curves | `review_history.csv` | How do launches compare across franchises? |

You can start right away. Review history covers each game's whole life from the first run, and the
player charts fill in as hourly data builds up. The heatmap reads best after a week.

## 1. Get the data and the app

1. After the **Publish (daily)** workflow has run, download the four CSVs from `data/exports/` into one
   folder. On GitHub, open each file and click **Download raw file**, or `git pull`.
2. Install **Tableau Public** (the free desktop app, also called Tableau Desktop Public Edition) from
   [public.tableau.com](https://public.tableau.com) and sign in.

## 2. Connect

1. **Connect → To a File → Text file** → `game_summary.csv`.
2. For each of the other three CSVs, use **Data → New Data Source → Text file**. You'll end up with four
   data sources, one per file.
3. Tableau usually shows `player_count` as **Player Count**, `snapshot_hour_pt` as **Snapshot Hour Pt** and so on.
   On each Data Source tab, check that `snapshot_hour_pt` is **Date & Time** and that `date_pt`, `month` and
   `release_date` are **Date**. If **App Id**, **Hour Pt** or **Months Since Release** lands under Measures,
   right-click it and choose **Convert to Dimension**.

Every CSV has **Game** and **Franchise** columns, so Tableau can filter across all four sources (step 4).

## 3. Build the sheets

### Scorecard (`game_summary`)
1. Drag **Game** to Rows. Drag **Measure Names** to Columns and **Measure Values** to Text.
2. On the Measure Values card, keep **Players Now**, **Peak 24h**, **Avg 7d**, **Avg 7d Change Pct**,
   **Pct Positive All Time**, **Pct Positive Last 30d** and **Discount Percent**. Drag the rest off.
3. Sort Game by **Players Now**, descending.
4. The `pct` columns are already percentages (50.0 means 50%). Format them with **Format → Numbers →
   Number (Custom)**, 1 decimal, suffix `%`.

### Player trend (`hourly_players`)
1. Drag **Snapshot Hour Pt** to Columns. Right-click it and choose **Exact Date** to get a continuous axis.
2. Drag **Player Count** to Rows and **Game** to Color.
3. Right-click **Franchise** and choose **Show Filter**. The biggest games dwarf the small ones, so the
   franchise filter, or a log axis (**Edit Axis → Logarithmic**), helps.

### When people play (`hourly_players`)
1. Create a calculated field (**Analysis → Create Calculated Field**) named **Player Index**:
   ```
   [Player Count] / {FIXED [App Id] : AVG([Player Count])}
   ```
   1.0 means a game's normal level, so big and small games can share one heatmap.
2. Drag **Hour Pt** (as a dimension) to Columns and **Weekday Pt** to Rows. To order the weekdays,
   right-click **Weekday Pt → Sort → Sort By: Field → Weekday Num Pt, Minimum, Ascending**.
3. Set the Marks type to **Square** and drag **Player Index** to Color (as AVG). Under **Edit Colors**, choose a
   diverging palette, then under **Advanced** set **Center** to 1.
4. Format Player Index as a percentage with no decimals. Title the sheet
   "When people play (Pacific time). 100% = each game's average".

### Do sales move players? (`daily_game_metrics`)
1. Drag **Date Pt** to Columns and choose **Exact Date**.
2. Drag **Avg Players** to Rows, then **Max Discount Percent** to Rows. Right-click the second pill and
   choose **Dual Axis**.
3. On the Marks cards, make **Avg Players** a **Line** and **Max Discount Percent** a **Bar** at about 40% opacity.
   Right-click the right axis and choose **Edit Axis → Fixed 0–100**, titled "Discount %".
4. Show a **Game** filter. In the filter card's menu, choose **Single Value (dropdown)**.

### Review sentiment (`review_history`)
1. Create a calculated field **Negative (down)** = `-SUM([Negative])`.
2. Drag **Month** to Columns, right-click it and choose the continuous **Month**.
3. Drag **Positive** to Rows, then drop **Negative (down)** onto the same axis. Tableau switches to Measure Values.
4. Set the Marks type to **Bar** and drag **Measure Names** to Color: blue for positive, red for negative. This
   mirrors the review chart on Steam's store pages.
5. Add a single-value **Game** filter.

### Launch curves (`review_history`)
1. Drag **Months Since Release** (as a continuous dimension) to Columns and **Reviews** to Rows. Drag **Game** to Color.
2. Filter **Months Since Release** to 0–24 and show the **Franchise** filter.
   This shows how quickly each launch drew reviews, a rough proxy for launch momentum on Steam.

## 4. Assemble the dashboard

1. **Dashboard → New Dashboard.** Set Size to **Fixed size**, 1200 px wide, with the height to fit (about 1700 px).
2. Lay it out from top to bottom:
   - A Text object with the title **Capcom on Steam: Player & Review Pulse** and the subtitle
     *Hourly Steam data collected by an automated pipeline, updated daily.*
   - Scorecard
   - Player trend | When people play
   - Do sales move players? | Review sentiment
   - Launch curves
   - A footer Text object: *Independent project, not affiliated with Capcom or Valve. Player counts are
     concurrent players at each hourly snapshot (Pacific time), not sales. Source code:
     github.com/&lt;you&gt;/capcom-steam-pulse*
3. Show the **Franchise** filter once at the top. From its card menu, choose **Apply to Worksheets → All Using
   Related Data Sources**. Do the same for the **Game** dropdown.
4. Keep it text-only, with no logos or game art. That looks cleaner and stays clear of Capcom's IP.

## 5. Publish

1. **File → Save to Tableau Public As…** and name it "Capcom on Steam: Player & Review Pulse".
2. On your Tableau Public profile, open the viz settings. Hide the sheet tabs if you only want the dashboard
   to show, and add a description that links to the GitHub repo.
3. Copy the link into `config/project.toml` (`dashboard_url`) and the top of the README. Save a screenshot
   as `docs/dashboard.png` and uncomment the image line in the README.

## 6. Keep it fresh

**Manual refresh (default):** get the latest CSVs with `git pull` and open the workbook. Refresh each data
source (**Data → *source name* → Refresh**), then save to Tableau Public again. It takes about two minutes,
so do it before you share the link.

**Automatic daily refresh (optional):** the Publish job can also write the views to a Google Sheet. Tableau
Public can then refresh the dashboard from that sheet once a day on its own.
1. Create an empty Google Sheet and copy its ID from the URL (the long string between `/d/` and `/edit`).
2. In the [Google Cloud console](https://console.cloud.google.com), create a project and enable the
   **Google Sheets API**. Create a **service account** (no roles needed), then add a **JSON key** and
   download it.
3. Share the Google Sheet with the service account's email address as an **Editor**.
4. Add two repository secrets: `GOOGLE_SHEET_ID` (the ID) and `GOOGLE_SERVICE_ACCOUNT_JSON` (the full
   contents of the JSON key file).
5. Run **Publish (daily)**. The sheet gets four tabs (`game_summary`, `daily_game_metrics`, `hourly_players`
   with the last 90 days, and `review_history`). If anything goes wrong, the report's data quality section
   shows a `google_sheets_sync` warning, and the CSVs still publish.
6. In Tableau Public, connect with **Google Drive** (under **To a Server**, sometimes under **More**)
   instead of text files, with one data source per tab. When you save to Tableau Public, tick
   **Keep this data in sync**.
