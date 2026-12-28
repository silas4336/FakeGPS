# FakeGPS 交接（2026-12-28）

分支 `duet/2026-12-28-FakeGPS`，從 `origin/main`（`4d9fe50`）開。只動 `crossplatform/` 和說明文件；Swift 版、CI、`requirements.txt`、tunnel 指令順序、`--rsd` 位置、本機 API 的 Host／Origin 檢查都沒改。

**合併這一支就全部進去**：遠端的 `main`、`nightly/2026-11-27`、`review/2026-12-09-claude`、`review/2026-12-10-r2` 逐一比對過，沒有任何一個提交是這個分支缺少的。舊分支都沒動，合併後要刪也不會少東西。

## 修了什麼

每一項都先寫會失敗的測試再修，新測試在 `crossplatform/test_r11_edges.py`。

**後端 `app.py`**

| 原本的問題 | 現在 |
|---|---|
| 沒裝 pymobiledevice3 或 Apple 裝置 app 時，畫面只說「插上 iPhone」，連線鈕又按不下去，看不到原因 | 網頁直接說原因，也能按連線看完整輸出 |
| macOS／Linux 按 Ctrl+C，tunnel 比主程式先死，位置恢復不了；關終端機視窗或 `kill` 則什麼都沒收 | 都走同一套關閉流程，先恢復位置再收 tunnel（子程序各自開一個 session，只影響 macOS／Linux）。`nohup` 開的不受影響 |
| 沒連手機也先查路線（最久 30 秒，起終點也送出去）才說沒連線 | 先檢查連線 |
| 起點和終點是同一點：停掉模擬，馬上說「已抵達終點」 | 直接說明，原本的模擬不受影響 |
| `import app` 就在使用者目錄建 `.fakegps`；程式開著時刪掉它，書籤和路線都存不了 | 存檔時才建，被刪了會重建 |
| 開 tunnel 的程序本身失敗（防毒擋下）時，步驟永遠停在「② 建立 tunnel」 | 照一般失敗回報，附原因 |
| 關分頁、重新整理時，視窗印兩大段 traceback | 不印；真正的錯誤照樣印 |
| 連線只能排 5 條，幾個分頁同時重新整理會被重設 | 加到 128 |

**網頁 `index.html`**

- 注音／拼音選完字才搜尋；按 Enter 馬上查，座標欄按 Enter 等於「設定」。
- 多認得 Apple 地圖 `coordinate=`、OpenStreetMap、`geo:` 連結和「店名 網址」。短網址會說明怎麼做，不再把網址送去搜尋服務。
- 查路線、清除、設定、搜尋都看得出正在進行；查無結果有文字；提示停留時間跟著字數走。
- 「設為起點」可以改回最近設定的位置（原本只能重新整理網頁）。
- 重新整理後會選起手機目前的模擬位置，搖桿可以接著用；接手別處開始的路線會顯示走到哪。
- 書籤、最近使用、搜尋結果可以用鍵盤操作；控制項有名稱；文字對比都在 4.5 以上。

**測試與工具**

- `main` 上的並發測試（`test_r5`、`test_app`）在機器忙時會偶發失敗，實測 8 次失敗 6 次。原因是連線排隊太短，加上一個正常結果沒列進去。修完連跑 20 次都過。
- `devtools/fake_server.py` 說不碰 `~/.fakegps`，其實會寫進真的 `settings.json`，已修。
- `test_r7` 的連按測試第一條剛好起終點相同，起點換成另一個點；`test_r9`、`ui_check.py` 各改一行選擇器，配合書籤改成按鈕。

## 跑過的測試

```
cd crossplatform && HOME=$(mktemp -d) python3 -m unittest discover -p "test_*.py"
```

342 項全過，跳過 8 項（原有 291 項，新增 51 項），74 秒。沒有任何對外連線。

跳過的 8 項：7 項要 Windows，1 項要 Playwright（量版面）。

真的使用者目錄跑完沒有任何新檔案。

## 需要本機實測

1. **Windows 跑全部測試**：`py -m unittest discover -p "test_*.py"`，把 7 項 Windows 專用的補上。
2. **Windows ＋ iPhone 走一遍**：連線 → 設定 → 開始移動 → 清除，再設一次位置後按視窗的 X，確認手機回到真實位置。
3. **Mac ＋ iPhone**：連線並設定位置後，分別按 Ctrl+C、直接關終端機視窗，確認手機回到真實位置。這裡只用虛擬終端機和假的 pymobiledevice3 測過，沒經過 `sudo`。
4. **看一次畫面**：雲端沒有瀏覽器，版面和顏色沒有實際看過。有 Playwright 的話跑 `py devtools/ui_check.py` 和 `test_r9_burn.NarrowLayoutTest`。
5. **注音輸入法**：在搜尋框打「台北車站」，選字途中不該出現搜尋結果。
6. **關掉 Apple 裝置 app 再開 FakeGPS**：提示應該是「連不到 Apple 的 USB 服務」。判斷用的關鍵字 `usbmuxd` 沒有對過真的輸出；不符的話會改顯示原始錯誤的最後一行。

## 需要決定

1. **要不要併回 `main`**：建議做完上面 1、2 再併。
2. **Leaflet 從 unpkg 載入，沒有完整性檢查**：FakeGPS 用系統管理員身分跑，建議加 `integrity`，或把檔案放進 repo（順便解決沒網路時地圖載不出來）。`ui_check.py` 攔截 Leaflet 的方式要跟著改，所以這次沒動。
3. **換手機要重開程式**：連上後不能切換裝置。要的話可以加「中斷連線」鈕，需要真機驗證。

## 回併

```
git fetch origin
git checkout main && git pull --ff-only
git merge --no-ff origin/duet/2026-12-28-FakeGPS
cd crossplatform && py -m unittest discover -p "test_*.py"
git push origin main
```

`main` 目前沒有新提交，不會有衝突。
