# Xiaomi go2rtc local

把小米攝影機帶進 Home Assistant，**而且斷了外網也能看**。

這是一個 Home Assistant 整合 + 一個簽章刷新器。它讓任何一台 Home Assistant
都能自己建立完整的本地化條件，不需要依賴別的機器。

---

## 它解決什麼問題

go2rtc 讀小米相機有兩種來源：

| 來源 | 形式 | 外網斷了會怎樣 |
|---|---|---|
| 雲端來源 | `xiaomi://<帳號>:cn@<ip>?did=..&model=..` | ❌ 每次 dial 都要去小米雲端解析簽章，連不上就開不了 |
| 簽章來源 | `xiaomi://<ip>?client_private=..&sign=..` | ✅ 簽章寫在網址裡，完全不碰雲端 |

**簽章來源**才是本地化的關鍵。簽章約 2～2.5 小時過期，所以要有人定期刷新。
這個 repo 把刷新器**放進整合裡**——裝了整合就一起有了，不用再裝第二個東西。

---

## 怎麼裝

### 1. HACS（推薦）

把這個 repo 加進 HACS 的 **Custom repositories**，然後安裝
**Xiaomi go2rtc local**。

安裝完整合會出現在 `/config/custom_components/xiaomi_go2rtc/`。

### 2. 手動

把 `custom_components/xiaomi_go2rtc/` 整個資料夾丟到你的 HA 的
`/config/custom_components/` 下面，然後**重啟 Home Assistant**。

---

## 第一次設定

**設定 → 整合 → 加上整合 → Xiaomi go2rtc**

| 欄位 | 填什麼 |
|---|---|
| go2rtc 網址 | `http://127.0.0.1:1984`（go2rtc add-on 預設就是這樣） |
| 地區 | 中國請填 `cn` |
| RTSP 網址 | **留空即可**，會從 go2rtc 網址自動推導（`1984` → `8554`） |
| 串流前綴 | `xiaomi_cam`（預設） |
| 唯讀模式 | **不要打勾**（見下） |

接著整合會要你的小米帳號密碼。**密碼只交給 go2rtc，不會存在 HA 的設定裡。**

> 小米要求驗證（驗證碼／圖形驗證）時，整合會跳出對應的畫面讓你填。

選好相機之後，整合會：

1. 用小米雲端列出你帳號裡的相機
2. 在 go2rtc 幫每台相機建一條 stream
3. 探測每台相機實際用的是哪種編碼
4. 遇到瀏覽器播不了的編碼，**自己建立 H.264 轉碼 stream**
5. 背景開始刷新簽章，讓相機斷外網也能看

---

## H.265 的相機怎麼辦

有些小米相機只出 **H.265**。瀏覽器沒有 H.265 解碼器（Chrome 的 WebRTC
不支援），所以那種相機在 HA 卡片裡會**一片黑**，但 RTSP 拉得出來。

go2rtc 可以用 ffmpeg 轉成 H.264 解決。這個整合會**自己建立**那條轉碼 stream：

```yaml
xiaomi_cam158_h264:
  - ffmpeg:rtsp://127.0.0.1:8554/xiaomi_cam158#video=h264#audio=aac#timeout=20
```

三個容易做錯的地方，整合都處理了：

- **轉碼來源指向同一台 go2rtc 的本機 RTSP 埠**，不是相機。
  指向相機會造成兩條直連 session，而小米相機只接受一條。
- **轉碼 stream 用另一個名稱**，不跟自己讀。
  自己讀自己會讓 ffmpeg 讀自己剛寫出的東西，畫面斷續。
- **timeout 拉到 20 秒**。go2rtc 預設給 ffmpeg 5 秒，
  小米相機第一次 dial 常常超過 5 秒，轉碼器會在剛啟動就失敗。

已經是 H.264 的相機**不會**被加上轉碼 stream——多一個轉碼器就是多一個
producer 跟相機搶連線。

轉碼 stream 會設 preload 保持常駐。沒有 preload 的話 producer 閒置就被停掉，
每次開卡片都要重新 dial 相機，實測要 16 秒才出畫面。

---

## 快照為什麼會是黑的

Home Assistant 對快照有**十秒的硬性期限**。而 go2rtc 的
`/api/frame.jpeg` 是回**下一個關鍵幀**，小米相機的關鍵幀間隔長達
**17 到 54 秒**。期限先到，畫面就是一片黑。

整合用兩層快取解決：

1. **go2rtc 自己的 keyframe 快取**（`?cache=`）。背景取圖時帶上這個參數，
   go2rtc 就會保留上一個關鍵幀。實測同一台相機：冷啟 57 秒 → 命中 **0.003 秒**。
2. **整合自己的快照快取**。每一台相機有一個背景 task 持續取圖，
   Home Assistant 要圖時直接拿現成的。

每台相機的 task 是**分開**的，所以一台沒有回應的相機不會拖住其他相機的快取。
快取存活時間（10 秒）刻意短於輪詢間隔（15 秒），這樣每輪都會拿到新畫面，
不會拿舊畫面續命。

---

## 唯讀模式是什麼

**預設不要開。** 唯讀模式是給「第二台 HA」用的：

- 唯讀模式：這台 HA 只讀別人 go2rtc 已經有的 stream，不碰相機、不碰雲端
- 一般模式：這台 HA 自己直連相機，自己建 stream，自己刷新簽章

**同一台小米相機只容一個直連 session。** 如果兩台 HA 都直連同一台相機，
它們會互搶，畫面反而壞掉。所以：

- 新的 HA → 用**一般模式**
- 已經有另一台在直連 → 才用**唯讀模式**指過去

唯讀模式**不會**自己建轉碼 stream，也不會刷新簽章——那些都要動到相機。
唯讀時請確認對方 go2rtc 已經有 `_h264` 的轉碼 stream。

---

## 簽章刷新怎麼運作

1. 整合探測 stream 時，go2rtc 會**真的 dial 相機**，簽章網址就出現了
2. 刷新器把簽章網址寫回該相機的 stream（簽章來源放第一順位）
3. 雲端來源留在第二順位當備援——外網回來時，它能生出新簽章

刷新器另外會從 go2rtc 的 log 抓簽章，作為探測拿不到時的備援：

> **go2rtc 的 log level 必須是 `debug` 或 `trace`**，log 才有簽章可抓。
> go2rtc add-on 的設定裡可以改。整合會在 log level 太低時寫警告。

**刷新器會主動拉一次 stream。** 這是必要的：go2rtc 只有在**真的 dial 相機**時
才會把簽章寫進 log。沒有人看畫面的時候沒有人 dial，就沒有簽章可以抓——
簽章刷新會自己卡死。拉一次 stream 逼出 dial，簽章就出現了。

刷新器只寫**真的有變化**的 stream。go2rtc 每改一次 stream 就會重建 stream 物件、
把正在跑的 producer detach 掉，無謂的寫入會讓畫面卡頓。

---

## 隱私

- **整合不存任何小米憑證。** 帳號、密碼、pass token 全在 go2rtc 裡。
- 簽章網址只在執行時期從 log 抓出，直接寫回 go2rtc，**不落地、不記錄**。
- HA 的備份裡不會有小米帳號。

---

## 開發

```bash
pip install pytest pytest-asyncio pytest-homeassistant-custom-component
pytest tests/ -q
```

---

## 授權

MIT
