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
3. 背景開始刷新簽章，讓相機斷外網也能看

---

## 唯讀模式是什麼

**預設不要開。** 唯讀模式是給「第二台 HA」用的：

- 唯讀模式：這台 HA 只讀別人 go2rtc 已經有的 stream，不碰相機、不碰雲端
- 一般模式：這台 HA 自己直連相機，自己建 stream，自己刷新簽章

**同一台小米相機只容一個直連 session。** 如果兩台 HA 都直連同一台相機，
它們會互搶，畫面反而壞掉。所以：

- 新的 HA → 用**一般模式**
- 已經有另一台在直連 → 才用**唯讀模式**指過去

---

## 簽章刷新怎麼運作

1. go2rtc 在 log level `debug` 以上時，會把每次 dial 的**簽章網址**寫進 log
2. 刷新器從 log 抓出簽章網址，寫回該相機的 stream（簽章來源放第一順位）
3. 雲端來源留在第二順位當備援——外網回來時，它能生出新簽章

> **go2rtc 的 log level 必須是 `debug` 或 `trace`**，否則抓不到簽章。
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
