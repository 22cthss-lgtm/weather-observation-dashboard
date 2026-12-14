# 氣象圖資靜態資料更新

Python Fetcher → 原有 Services → ImagePayload → 靜態 JSON → React。
不需要 Flask、SQLite 或原始後端專案。圖片流程不需 API Key；雨量排行需執行端的 CWA_API_KEY。

## 安裝與執行

在專案根目錄執行（Python 3.10 以上）：

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r fetchers\requirements.txt

# 更新全部已移植資源（含本階段三種當日圖資與雨量排行）
.\.venv\Scripts\python.exe -B fetchers\update_images.py

# 僅更新第四階段四種單圖
.\.venv\Scripts\python.exe -B fetchers\update_images.py temperature weather_chart 850hpa tchp

# 僅更新第五階段四種群組
.\.venv\Scripts\python.exe -B fetchers\update_images.py cimss_wind_analysis cimss_steering_flow seaice_arctic seaice_antarctic

# 原有 SST 入口仍可使用
.\.venv\Scripts\python.exe -B fetchers\update_sst.py
```

Windows 需求包含 tzdata，供 ZoneInfo("Asia/Taipei") 使用。
預設輸出以入口檔案位置定位，不依賴工作目錄。
可用 `--output-root <目錄>` 指定另一個 images 根目錄。
省略產品參數會更新全部；未知產品名稱在抓取前即回報錯誤。

## 共用設計與資料契約

`update_images.py` 註冊表只對應 Service 與指定抓取方法，CWA 不呼叫
會順便抓取其他產品的 fetch()。沿用原有來源解析、發布延遲及回溯搜尋邏輯。
`src/publication.py` 統一處理驗證、序列化及原子寫檔；update_sst.py 也使用此模組。
新產品只需新增註冊及必要的時間解析，不需複製發布流程。

每個產品輸出至 `frontend/public/data/images/{type}/latest.json`。
內容為單一物件，保留七個欄位：image_type、source、title、image_url、
source_url、fetched_at、image_time。不新增資料庫 ID 或外層包裝。
圖片保留官方遠端網址，不在 public 儲存或重新託管圖片；群組抓取時會讀取圖片內容驗證與解析時間。

| type | 原有來源／Service | image_time 語意 |
| --- | --- | --- |
| sst | JMA／OceanService | 每日產品日期，YYYY-MM-DD |
| temperature | CWA／fetch_temperature | 台北時刻，ISO 8601 含 +08:00 |
| weather_chart | CWA／fetch_weather_chart | 已知時含 +08:00；未知為 null |
| 850hpa | KMA／KMAService | 韓國時刻，ISO 8601 含 +09:00 |
| tchp | CWA／fetch_tchp | 每日產品日期，YYYY-MM-DD |

fetched_at 一律為實際取得 metadata 的 UTC 時間，含 +00:00。
不把抓取時間、網址快取參數或 HTTP Last-Modified 當成圖片觀測時間。
KMA API 的 tm 是 KST；回溯圖片檔名是 UTC，轉換後代表相同時刻。
TCHP 來源只有日期，不補上午夜或推測觀測時區。
目前 CWA 天氣圖頁面未提供既有解析器可辨識的圖片時刻，因此保留 null；
原 ImagePage 顯示轉成台北時間的 Fetched At。

## 失敗處理

- metadata、解析或圖片驗證失敗，保留該產品上一次成功的 JSON。
- 發布前確認圖片 HTTP 狀態與 image Content-Type；HTML 錯誤頁不算成功。
- 單圖必須恰好一筆；群組必須完整且無重複、額外或錯組子圖。全部通過欄位、網址及時間驗證後，才開始寫入。
- 先寫同目錄暫存檔並 flush/fsync，再原子替換；寫入失敗清理暫存檔。
- 各圖資獨立更新，單一失敗不阻止其他產品；任一失敗時整批退出碼為 1，
  錯誤寫入 stderr。首次抓取失敗不建立空 JSON。
- 舊檔可能因來源中斷而過期，可由 fetched_at 追查最後成功抓取時間。

## React 與部署

api.js 的十二種 latest-image 類型讀取各自靜態路徑，尊重 Vite BASE_URL，
使用 cache: "no-cache"，失敗不回退 Flask。Dashboard、ImagePage、CimssPage、SeaIcePage、CSS 與路由均不變；雷達、衛星、雨量頁按第六階段調整。
雷達、衛星、雨量頁的最新圖、當日時次、雨量單日圖與排行皆讀取靜態資料；沒有網頁回補 API 呼叫。

```powershell
cd frontend
npm install
npm run dev
```

詳細頁為 /images/temperature、/images/weather_chart、/images/850hpa、
/images/tchp 及 /images/sst。本機更新 JSON 後重新整理即可；
正式發佈必須更新 JSON 後重新 Build。Vite 會將 public 資源原樣複製至
`dist/data/images/{type}/latest.json`。
部署到 Repository 子路徑時，`npm run build:pages`（`frontend/scripts/pages-build.mjs`）依
`PAGES_BASE_PATH` 設定 Vite base，React Router 的 basename 跟隨 `BASE_URL`，並為每條路由
預先產生入口頁。雲端排程與發布見下方「手動更新並發布」一節及 [系統架構](../docs/ARCHITECTURE.md)。

## 驗證

```powershell
# 專案根目錄
.\.venv\Scripts\python.exe -B -m unittest discover -s fetchers\tests -v
cd frontend
npm test -- --run
npm run build
```

Python 測試覆蓋圖片時間、KMA API／回溯一致性、產品選擇、來源失敗、
空／多筆／無效資料保留舊檔、圖片驗證失敗、原子替換及無 Flask／資料庫匯入。
React 測試涵蓋根目錄與子路徑、讀取失敗不回退，以及 Dashboard／詳細頁呈現。
整合測試使用 `fetchers/tests/fixtures/public-data/` 中固定的真實 Fetcher 輸出樣本（Python 與前端共用），
不讀 `frontend/public/data/`，所以不需要先執行 Fetcher；單元測試也不會寫入 public。
`frontend/public/data/` 是本機 Fetcher 的輸出位置，已列在 `.gitignore`，不納入版本控制。


## 第五階段：CIMSS 與 Sea Ice 群組

四組皆沿用同一個 update_images.py 入口與 src/publication.py 原子 writer。
原有兩個 Service 保留來源網頁解析，新增圖片 HTTP／MIME／非空內容驗證。
單圖 PRODUCTS 與群組 GROUP_PRODUCTS 分開註冊，省略參數會更新全部九種資源。

| 群組 type | 子圖數 | images[] 順序（第一張為代表圖） |
| --- | --- | --- |
| cimss_wind_analysis | 2 | Wind Shear → 850mb Vorticity |
| cimss_steering_flow | 6 | 200–700 → 250–850 → 300–850 → 400–850 → 500–850 → 700–850 mb |
| seaice_arctic | 3 | Extent → Concentration → Time Series |
| seaice_antarctic | 3 | Extent → Concentration → Time Series |

每組輸出至 `frontend/public/data/images/{type}/latest.json`。
頂層七欄位加 images[]，每個子圖維持七欄位；沒有資料庫欄位：

```text
{
  image_type: 群組 type,
  source, title, image_url, source_url, fetched_at, image_time: 代表圖的欄位,
  images: [
    { image_type: 子圖 type, source, title, image_url, source_url, fetched_at, image_time },
    ...其餘完整子圖，順序如上表
  ]
}
```

頂層除 image_type 外，從第一張子圖複製全部欄位，Dashboard 顯示同一張代表圖。
每張子圖 fetched_at 為建構 payload 的 UTC 時間；頂層值跟隨代表圖，
不是另外推算的全群組最後完成時間。原詳細頁依各子圖自己的時間顯示。

CIMSS 只接受圖片內容中明確的 UTC／Z 文字時間，輸出 ISO 8601 +00:00。
Sea Ice 若解析到產品日期，使用 YYYY-MM-DD，不虛構午夜。
HTTP Last-Modified 不代表產品觀測時間，發布時不作為 image_time 備援。
有效圖片未包含既有解析器可辨識的文字時，image_time 合法為 null，
標題不加 None，詳細頁沿用原本 Fetched At 顯示方式。
這不是 OCR；點陣圖中可見的印字時間不保證能由原始 bytes 解析。

2026-10-22 真實抓取四組皆成功，已驗證 14 張非空官方圖片；
目前各子圖 image_time 均為 null。若需精確產品時刻，仍須查看原圖印字。
群組不強迫全部子圖同時刻，各自保留來源資訊，也不以最晚時間覆蓋其他子圖。
任一來源、子圖、必要欄位或替換步驟失敗，整組保留上一份完整 JSON。

新增 test_groups.py 使用 unittest，涵蓋四組契約／排序／代表圖、
不完整／重複／額外／錯組／無效欄位、來源頁面及最後一張失敗、
產生器中斷、替換失敗、日期與未知時間、圖片 MIME／HTTP／空內容等。
前端 groups.test.jsx 讀取真實輸出，使用既有 App 路由測試四張卡片與全部 14 個子圖切換。
api.test.js 涵蓋四組的根目錄與子路徑 URL，以及讀取失敗不回退 API。

（第五階段當時的紀錄：該階段沒有修改其他未移植產品、沒有設定 Actions／Pages，也沒有 commit 或 push。）


## 第六階段：雷達、衛星、雨量當日資料

在 C:\Weather_Integration_Static 執行（已安裝 requirements.txt）：

```powershell
python -B fetchers/update_images.py radar satellite rainfall rainfall_rankings
```

這次開發已實際執行，不需立即重跑；此命令供日後更新。
只指定以上四項時不更新其他圖資。全部作業會繼續嘗試，即使其中一項失敗。
不需要也不會啟動 Flask／SQLite。這個本機指令本身不設定排程或發布作業、不 commit/push；
雲端的自動更新與發布見下方「手動更新並發布」一節。

### 機密設定

專案根目錄 `.env`（已被 Git 忽略）：

```text
CWA_API_KEY=你的授權碼
```

也可在執行環境設定 CWA_API_KEY。既有環境變數優先於 .env。
由 python-dotenv 讀取根目錄檔案，不使用會載入 SQLite 的 src.config。
請勿改用 VITE_ 變數，不要把 Key 放進 public、分享網址或提交 Git。
缺少 Key、來源失敗或格式異常時保留前次成功排行。
公開內容只包含固定的排行欄位，不寫入原始回應、請求授權參數或來源例外。

### 當日時次

| type | 台北當日起點 | 間隔 |
| --- | --- | --- |
| radar | 00:00 | 10 分鐘 |
| satellite | 00:00 | 10 分鐘 |
| rainfall | 00:30 | 30 分鐘 |

Fetcher 先確認最新有效圖片，再以原 CWAService 時次產生器與網址建構器蒐集
起點至該圖片時刻。這是資料產生端的工作，網頁重新整理不會向 CWA 執行回補。
最多六個獨立 URL 同時驗證，只讀取少量圖片 bytes，不將圖片保存到 public。
404／410 記為 missing；網路、HTTP 或驗證異常記為 failed。
官方圖片網址未必永久有效；既有歷史 metadata 不是圖片歸檔。

| 輸出路徑（相對 frontend/public） | 結構 |
| --- | --- |
| data/images/{type}/latest.json | 原七欄位圖片物件 |
| data/images/{type}/history/YYYY-MM-DD.json（2026-11-10 起 refresh 只保留台北當日與 latest 所屬日期） | schema_version=2、image_type、date、timezone、updated_at、range_start/end、expected_count、complete、pending[]、missing[]、failed[]、official_missing[]、legacy_unknown[]、items[] |
| data/images/rainfall/daily/latest.json | date、timezone、fetched_at、items[]（三張官方單日圖） |
| data/rainfall/rankings/latest.json | source、dataset_id、fetched_at、rankings（各期間） |

history.items 每筆保留七個圖片欄位，依 image_time 升冪排列。
相同日期重跑以時刻去重並合併，只新增已驗證資料，先前成功紀錄不因缺圖消失。
明確 CLI 全部候選都失敗／不存在時不覆蓋舊日期檔。部分成功可以累積；
有界 due 流程的未探查時次列 pending，404／410 列 missing，實際請求／驗證異常列 failed，
既定衛星排除列 official_missing，舊版無可靠證據的混合缺漏列 legacy_unknown。
五種清單與 items 互斥、完整涵蓋範圍；五種清單皆空才 complete=true。
歷史缺漏不阻擋有效 latest 更新；產品退出結果不等同歷史全部成功。
無 schema_version 的舊 history 仍按舊契約驗證、恢復原 bytes；僅當日重寫時升為 v2，
可用相容私有 state 辨別者沿用證據，其餘保留 legacy_unknown，直到真正探查。
沒有任意跨日查詢 UI；不自動刪除舊檔，也不承諾官方 URL 的長期可用性。

最新圖片時刻帶 +08:00，抓取／寫入時間是 UTC。
來源最新時刻倒退時保留較新的成功 latest；未來時間與不合時次的資料拒絕發布。
跨午夜尚無當日圖時保留舊圖，頁面明示日期且不把前一日時次塞進今日選單。
雨量 00:00 圖屬於已結束的單日累積，不能作為當日 00:30 起的時次。

每份 JSON 沿用 src/publication.py 的同目錄暫存檔／fsync／原子替換。
latest、history、daily、ranking 是獨立成功資源，並非跨多檔交易；例如最新圖成功
但歷史掃描失敗，會保留成功最新圖及先前歷史，並回報未完成項目，不誤稱全部失敗。

### 官方三張單日雨量圖

讀取官方 RainfallImg_Day.js 正常配色 Tab0 中 Day0、Day1、Day2 的首筆，
這與官方頁面切換單日圖使用的索引相同，不自行選取某日最後一張代替結算圖。
今日圖是今日 00:00 至圖資時刻；昨日圖是昨日 00:00 至今日 00:00；
前日圖是前日 00:00 至昨日 00:00。

每筆保留圖片七欄位，加 label、represented_date、accumulation_start、accumulation_end。
represented_date 僅有日期；image_time 可以是該日期隔日的午夜終點。
三張圖、日期與結算邊界全數通過驗證後才一次替換 daily JSON。
只要任一張缺失／日期不一致，就保留前次三張，頁面依實際日期提示尚未更新。
daily 抓取與顯示不依賴 latest/history 成功。

### 雨量排行與頁面

沿用 RainfallObservationService 取得 O-A0002-001、既有解析與期間映射。
資料庫儲存匯入只留在未使用的舊 refresh_observations 方法內，靜態流程完全不載入。
一次來源回應產生整份快照；同站重複資料取較新觀測，排除缺值、特殊碼、
非有限值及負雨量，零雨量有效。各期間降冪、站名與站碼穩定排序，最多前10筆。
保留原8個頁籤；JSON 另保留原服務支援的 today 期間，不新增頁籤。
每筆含 rank、station_id/name、county、town、rainfall、observed_at、fetched_at。
觀測時刻與抓取時刻分開，頁面顯示時轉台北時間。
排行是最近一次產生並發布的快照，切換頁籤不會觸發來源 API。

三頁移除 Backfill 按鈕，保留版面、CSS 與路由。共用小型 useCurrentImage
處理時次、午夜與局部失敗；SourceImage 在官方圖失效時顯示來源連結，
不悄悄改看另一個時刻。歷史、單日圖、排行的錯誤分區顯示。
所有新靜態 URL 尊重 Vite BASE_URL；正式更新需在抓取後重新 build／發布。

測試使用 unittest 與 Vitest，包含真實 public 輸出整合測試。
不會把測試模擬資料寫入 public。新輸出需先以 Fetcher 成功產生。


## 第七階段：本機持續自動更新

### 使用方式：兩個 PowerShell 視窗

第一個視窗執行既有前端：

```powershell
cd C:\Weather_Integration_Static\frontend
npm run dev
```

第二個視窗啟動本機更新程式（依既有環境也可將 python 換成 .venv 的 Python）：

```powershell
cd C:\Weather_Integration_Static
python -B fetchers/watch_images.py
```

啟動後立即更新全部已註冊的圖資與雨量排行。每一輪完成後等待10分鐘，
然後再更新；單輪執行時間不包含在等待時間內，所以不保證每個整10分準時執行。
更新程式持續運作時，你重新整理本機網站就會讀到最近成功產生的 JSON，
不是每次刷新才向官方抓取；圖片／觀測時間也可能早於抓取成功時間。
Vite 開發伺服器直接提供 public 資料，因此不需要每輪 build。

保持兩個視窗運作；在更新程式視窗按 Ctrl+C 可停止。
電腦休眠、關機或關閉該視窗後，更新不會繼續。本程式不會註冊開機啟動，
也不會安裝 Windows 排程工作、Codex 自動化、GitHub Actions 或 Pages 設定
（雲端的自動更新是另外的 workflow，見下方「手動更新並發布」一節）。
本次驗證只執行有終點的測試，沒有替你留下背景常駐程序。

### 調整間隔、選擇圖資及單次執行

```powershell
# 全部資源，每輪完成後等待5分鐘
python -B fetchers/watch_images.py --interval-minutes 5

# 只更新較頻繁變動的四種資料，每輪完成後等待10分鐘
python -B fetchers/watch_images.py radar satellite rainfall rainfall_rankings --interval-minutes 10

# 只跑一輪後退出（不會留在背景）
python -B fetchers/watch_images.py --once

# 有限輪數供維護驗證使用
python -B fetchers/watch_images.py temperature --interval-minutes 0.1 --max-cycles 2
```

預設全部資源採相同等待間隔，這是可設定的本機輪詢週期，不代表官方產品發布頻率。
較長週期的產品可能多次成功抓到同一產品日期。程式不會改變原 Service 的發布延遲、
圖片解析或當日掃描策略；目前當日時次仍會重新驗證候選圖片。
選擇子集合時，未選產品不會自動更新。較短間隔會增加來源請求量。

既有單次入口仍可使用，未來 CI 可繼續呼叫它，不需要把常駐迴圈搬到雲端：

```powershell
python -B fetchers/update_images.py radar satellite rainfall rainfall_rankings
```

兩個入口共用 src/update_runner.py 的 run_batch、相同更新方法與互斥鎖。
舊 update_sst.py 命令也接上同一個鎖定入口。使用者可在常駐等待期間執行單次更新，
但同一輸出目錄只允許一批正在抓取／寫檔；衝突的單次命令會退出，
常駐程式遇到衝突則跳過當輪、下輪再試。不能同時啟動兩個相同輸出目錄的常駐程式。

### 更新紀錄與錯誤處理

```powershell
# 查看最後一批結果及目前是否真的有程式持有執行鎖；不抓取資料
python -B fetchers/watch_images.py --status
```

預設私人狀態檔：`.runtime/updater/status.json`。
.runtime 已被 Git 忽略，且位於 public 外，不會隨 Vite build 發布。
內容包括：state、mode、pid、started_at、finished_at、next_run_at、selected_products、
last_batch_state，以及各圖資的最近嘗試、完成、最後成功時間與圖片／抓取時間。
時間採含 +00:00 的 UTC。檢視命令也檢查 OS 鎖，不把上次意外結束留下的 running
文字誤當成目前仍在執行。last_success_at 是該圖資更新方法完整成功的時間；
部分資源成功但方法整體回報未完成時，不冒稱整項已成功。

- running：目前正在執行一批；各資源也會顯示 running／success／failed。
- waiting：常駐程式等待下一輪，next_run_at 為預計時間。
- stopped：正常停止或 Ctrl+C；最後一批結果另看 last_batch_state。
- 單次批次結果為 success／partial_failure／failed，退出碼為0／1。
- Ctrl+C 退出碼為130；若在某個資源執行中停止，該資源記為 interrupted。

某項來源失敗不會中斷其他項；常駐模式下一輪會再試。
既有 JSON 仍由原 Fetcher 驗證與原子寫檔保護，狀態檔也沿用共用原子 writer。
狀態檔只放可控結果碼與時間，不寫入來源例外、原始回應、請求網址或 API Key。
終端錯誤使用通用訊息，避免帶有 Authorization 的來源例外被印出。

update.lock 用於單批互斥；watch.lock 用於常駐生命週期互斥。
OS 在程序退出或崩潰時自動釋放鎖；檔案保留存在是正常的，不需要手動刪除。
--output-root 可指定不同輸出目錄，其鎖與狀態隔離在 .runtime/updater 下的雜湊子目錄。

### 之後搬到 GitHub 的界線

單次抓取、驗證、JSON契約與失敗保留邏輯共用；雲端排程只需呼叫單次入口。
但 GitHub 執行前仍須恢復上一份成功資料快照、以秘密設定提供 Key，並接上
網站 build／部署與跨輪資料持久保存，不能把全新 runner 的檔案當成上次成功資料。
（第七階段當時這些雲端部分都還沒有實作。）現在已由 `pages-manual.yml` 實作：恢復上一份可信快照、
以 repository secret 注入 Key、建置部署並以 Actions artifact 跨輪保存，自動更新由 `weather-relay.yml`
派出，見下方「手動更新並發布」一節；仍不自動 commit 或 push。


### Windows 狀態檔暫時被占用

私人 status.json 的原子替換若碰到 Windows 讀取占用，會短暫重試。
持續無法寫入狀態時，終端會警告狀態可能過期，但本輪其餘圖資及後續更新仍會繼續。
若無法讀取既有狀態，也會繼續更新圖資，並跳過該輪狀態寫入，保留原有成功紀錄。
這項處理只用於私人執行紀錄，不會忽略圖資 JSON 的驗證或寫入失敗。
更新程式碼後，既有 Python 常駐程序需要 Ctrl+C 停止，再執行原指令才會載入修正。

## 8. 受保護的 JSON 快照（部署前準備）

新入口 `python -B fetchers/update_snapshot.py` 先恢復／驗證前一次有效快照，
在隔離候選目錄更新，再驗證並分類各 JSON；不修改目前本機網站的 public 資料。
所有既有 Fetcher 入口也已共用 HTTP 有限重試與來源額度，不另包整批重試。

完整說明、來源額度、資源結果、損壞恢復及第二階段保存／部署界線請見
[Fetcher 資料保護與快照](../docs/fetcher-protection.md)。
沒有建立遠端 `weather-data` 分支；雲端發布使用 Actions artifact 保存快照，見下方「手動更新並發布」一節。

## 9. 手動 Pages 發布準備

本機 `prepare_pages.py pack` 可將指定有效快照打包，供使用者手動上傳 Release，
再由 `pages-manual.yml`（只有 workflow_dispatch）以 explicit 來源下載確切附件／SHA、驗證與建置。
這個打包步驟不執行 Fetcher、不需要 CWA Key、不自動 commit。
首次傳輸、期限、GitHub 設定與提交清單請見 [手動 Pages 說明](../docs/manual-pages.md)。
測試用相依套件請安裝 `fetchers/requirements-dev.txt`（沿用 unittest，新增 YAML 驗證）。

## 手動更新並發布

新版支援 auto 選取快照與按圖資到期檢查，使用者確認的配置集中於 policies/。
資料與狀態分開保存、版本去重、分層保留與期限（資料 15 天、狀態 7 天）說明見 [按到期項目更新](../docs/due-refresh.md)。
`pages-manual.yml` 本身只有 workflow_dispatch；自動更新由 `weather-relay.yml` 接力控制器
約每 10 分鐘以 workflow_dispatch 派出一次 auto＋refresh 發布，cron 只作中斷時的備援
（見 [data-flow.md 第 13 節](../docs/data-flow.md)）。

沿用現有 Pages workflow，以 `refresh` 模式恢復指定有效快照、抓取資料並驗證發布；
`publish` 模式仍可只發布指定資料。explicit 來源可跨次使用明確 run ID 的 Actions artifact；
保存天數預設 15，且必須與 `policies/due-runtime.json` 一致。不自動 commit、不建立資料分支。
完整輸入、Secrets、失敗復原與保存政策的決定狀態見 [manual-refresh-pages.md](../docs/manual-refresh-pages.md)。

## 10. 熱帶系統官方路徑（`tropical_official`，2026-11-19 起在 `main`）

西北太平洋熱帶系統專區的後端任務。它不是圖資產品：不在 `registered_products()`、`IMAGE_TYPES` 或 `REQUIRED` 內，
不指定名稱時本機入口不會執行它。資料契約與設計決策見 [docs/tropical-cyclone/design.md](../docs/tropical-cyclone/design.md)。

- **來源**：CWA `datastore/W-C0034-005`（需要 `CWA_API_KEY`）、JMA `extra.xml`／`targetTc.json`／VPTW60 電文（必要時加長期 feed）、JTWC RSS 與 `.tcw`。
  每個來源固定 UA，同一來源請求間隔至少 1 秒，單次逾時 15 秒。
- **輸出**：`<資料根>/tropical/official/index.json`，以及每個系統的 `tropical/official/storms/{cyclone_id}/analysis.json`、`forecast.json`。
  先寫系統檔，最後寫索引；三個來源全部失敗時任務丟例外，舊檔保留。
- **排程**：`policies/due-intervals.json` 的第 14 項，每 1800 秒檢查一次，失敗依 600／1200／2400／3600 秒重試，排在 13 項圖資之後。
- **隔離**：在自己的 `http_scope()` 內執行，請求預算和 13 項分開；部署判定的「本輪嘗試全部失敗」規則排除 `tropical_` 任務；
  任務失敗或寫出不合契約的檔時，`checked_update` 只還原 `tropical/official/` 前綴。
- **清除**：只在 refresh 時，由 `snapshot_runner._prune_tropical` 刪除索引不再列出的系統檔；索引無效時不刪。報告欄位為 `pruned_tropical`。
- **本機執行**：不帶 `--output-root` 會寫進 `frontend/public/data/`。該資料夾已不納入版本控制，所以 git 不會出現變動，但會覆寫本機預覽資料；只想看抓取結果時，建議指定 `.runtime` 內的位置。

```powershell
.\.venv\Scripts\python.exe -B fetchers\update_images.py tropical_official --output-root .runtime\<資料夾>\images
```

- **停用**：從 `policies/due-intervals.json` 移除 `tropical_official`，並同步修改寫死任務清單的測試（如 `tests/test_scheduling.py`）。
  這會讓排程狀態重置一次（所有任務在下一輪全部到期）。**不得**移除快照白名單或 `src/tropical_contract.py`：
  已保存的快照含 `tropical/` 檔，沒有白名單的程式無法恢復它們。

## 11. 熱帶系統確定性模式路徑（`tropical_models`，S8 里程碑）

讀官方索引後，為 `active` 的系統抓 NOAA GFS／AIGFS 的 ATCF tracker 與 ECMWF IFS／AIFS 的 tf BUFR，對到官方系統後寫出模式路徑。
不是圖資產品，不指定名稱時本機入口不會執行它。資料契約見 [docs/tropical-cyclone/design.md](../docs/tropical-cyclone/design.md)（1.6、1.7、2.4、5.4、11e）。

- **來源**：`nomads.ncep.noaa.gov`（`noaa`，200 次／420 秒）、`data.ecmwf.int`（`ecmwf`，40 次／240 秒）；固定 UA，同來源間隔至少 1 秒，單次逾時 15 秒。不需要 API Key。
- **相依套件**：`requirements.txt` 的 `pybufrkit==0.2.25`、`bitstring>=3.1.9,<4`（bitstring 4 以上無法解碼）。沒裝時只有 ECMWF 失敗，但 `tests/test_tropical_models.py` 有 7 項會失敗。
- **輸出**：`<資料根>/tropical/models/index.json`（縮排）與 `tropical/models/storms/{cyclone_id}/{cycle}.json`（精簡格式）。先寫 cycle 檔，最後寫索引；兩個來源都失敗時丟 `AllSourcesFailed`，舊檔保留。
- **排程**：`policies/due-intervals.json` 第 15 項，每 3600 秒，失敗依 1800／3600／7200／14400 秒重試，排在 `tropical_official` 之後。
- **清除**：`snapshot_runner._prune_tropical` 依模式索引刪除不再列出的 cycle 檔；索引無效時不刪。
- **本機執行**：務必指定 `.runtime` 內的輸出位置；需要該位置已有官方索引，否則只寫空索引。

```powershell
.\.venv\Scripts\python.exe -B fetchers\update_images.py tropical_models --output-root .runtime\<資料夾>\images
```

- **停用**：從 `policies/due-intervals.json` 移除 `tropical_models`，同步修改 `tests/test_scheduling.py`、`tests/test_tropical_pipeline.py`，並把前端 `src/tropical/features.js` 的預設改為關閉。
  **不得**移除快照白名單或 `src/tropical_contract.py` 的模式驗證器。

## 12. 熱帶系統 Ensemble 路徑（`tropical_ensemble`，S10 里程碑）

讀官方索引後，為 `active` 的系統抓 NOAA GEFS／AIGEFS 的 ATCF tracker 成員檔與 ECMWF IFS-ENS／AIFS-ENS 的 tf BUFR，逐成員對到官方系統後寫出成員路徑。
不是圖資產品，不指定名稱時本機入口不會執行它。資料契約見 [docs/tropical-cyclone/design.md](../docs/tropical-cyclone/design.md)（1.8、1.9、5.4、6.1、11g）。

- **來源**：與確定性模式相同的 `noaa`、`ecmwf` 主機；任務在自己的 `http_scope()` 內執行，兩個來源的時間窗都從任務開始起算、共用 240 秒，每來源最多 200 次請求（`HttpPolicy` 的選用參數 `window_start`）。固定 UA，同來源間隔至少 1 秒。不需要 API Key。
- **請求**：先 ECMWF 後 NOAA；每個 Ensemble 每輪最多處理一個已發布的 cycle（最近 2 個，新的優先）。GEFS／AIGEFS 先探測第一個成員檔，是 200 才請求其餘 30 個；下載失敗或到達時間上限時，未取得的成員記進 `missing_files`，下一輪只補這些。沒有 `active` 系統時不發請求。
- **相依套件**：同確定性模式（`pybufrkit`、`bitstring<4`）。沒裝時 `tests/test_tropical_ensemble.py` 有 7 項會失敗。
- **輸出**：`<資料根>/tropical/ensemble/index.json`（縮排）與 `tropical/ensemble/storms/{cyclone_id}/{cycle}/{model}.json`（精簡格式）。JTWC 編號的橋接只唯讀 `tropical/models/index.json`。先寫成員檔，最後寫索引；兩個來源都失敗時丟 `AllSourcesFailed`，舊檔保留；到達時間上限不算來源失敗。
- **排程**：`policies/due-intervals.json` 第 16 項，每 3600 秒，失敗依 1800／3600／7200／14400 秒重試，排在 `tropical_models` 之後。
- **大小**：成員檔 192 KB、索引 16 KB、`tropical/ensemble/` 前綴 2.5 MB（超過時的捨棄順序見 design 11g G11）。
- **清除**：`snapshot_runner._prune_tropical` 依 Ensemble 索引刪除不再列出的成員檔，並往上移除空目錄到 `storms/` 為止；索引無效時不刪。
- **本機執行**：務必指定 `.runtime` 內的輸出位置；需要該位置已有官方索引，否則只寫空索引。

```powershell
.\.venv\Scripts\python.exe -B fetchers\update_images.py tropical_ensemble --output-root .runtime\<資料夾>\images
```

- **停用**：從 `policies/due-intervals.json` 移除 `tropical_ensemble`，同步修改 `tests/test_scheduling.py`、`tests/test_tropical_pipeline.py` 與 `tests/test_tropical_ensemble.py`（`PipelineTests` 也寫死任務清單），並把前端 `src/tropical/features.js` 的 `ENSEMBLE_LAYERS_ENABLED` 預設改為關閉（同步在 `src/tropical-ensemble-detail.test.jsx` 以 `vi.mock` 維持開啟）。
  **不得**移除快照白名單或 `src/tropical_contract.py` 的 Ensemble 驗證器。
