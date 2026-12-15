# Exbooks Domain Glossary

Exbooks 共享書籍平臺的 domain 詞彙。討論架構、命名 module、寫 ADR 時使用這些詞，
不要用代碼中的函式名（如 `book_add`）或類別名（如 `SharedBookHandler`）代替。

## 核心概念

- **發布（publish）**：將一冊實體書上架為 SharedBook 並進入 TRANSFERABLE 狀態的完整流程。
  含 OfficialBook 依 ISBN 建立（既有書目只補空白欄位，見「共用書目保護」）、封面處理、
  書況照片、FSM 初始轉換（S → T）。
  實作：`books/services/book_service.py::publish_book`。
- **更新（update）**：owner 修改已上架書籍的 SharedBook 欄位（OfficialBook 只補空白欄位）。
  Level 0 使用者無權限。實作：`update_book`。
- **共用書目保護（catalog protection）**：OfficialBook 由多位 owner 共用，一般使用者在發布
  或更新時只能補上空白欄位（分類「未分類」視同空白），不能覆寫既有內容；更正由管理員在
  Django admin 處理。封面同理：共用書目沒有封面時可補上；已有封面時使用者上傳的封面只存在
  自己那一冊（`SharedBook.cover_image`），顯示一律走 `SharedBook.display_cover`。
  「是否空白」在鎖住 OfficialBook（`select_for_update`）後重新判斷，併發發布不互相覆寫；
  上傳封面與書況照片走同一套驗證／重新編碼（JPG/PNG、5MB、輸出 .jpg），發布回滾時已存
  檔案會刪除，SharedBook 刪除或換封面時舊檔由 `books/signals.py` 清理。
  實作：`book_service.fill_blank_catalog_fields` / `_attach_cover`。
- **上架 / 下架（list / suspend）**：SharedBook 在 TRANSFERABLE ↔ SUSPENDED 之間的切換。
  實作：`list_book` / `suspend_book`，對外入口 `toggle_listing`。
- **即將到期（due soon）**：借閱者視角，MEETED 狀態且到期日落在提醒窗口內的交易。
  實作：`deals/services/overdue_service.py::get_due_soon_deals`。
- **逾期（overdue）**：MEETED 狀態且已過到期日的交易。公開展示、信用扣分與通知
  皆以此為依據。實作：`overdue_service`。
- **他人顯示名稱（display name）**：對其他使用者呈現的名稱只能是暱稱，暱稱空白時為
  「會員#<user pk>」；任何頁面、API、通知、Email、匯出都不得出現他人的 email 或由 email
  產生的帳號名稱（也不可用 `User.__str__` / `SharedBook.__str__` 組字串）。
  實作：`accounts/services/display_name_service.py::display_name_for`（模板 filter
  `user_tags.display_name`、DRF `DisplayNameField` 皆直接呼叫）。

- **AI 對話編排（chat orchestration）**：一輪 AI 對話的完整流程——tool 呼叫迴圈、
  發出 consent 請求、follow-up 二次呼叫、history 寫入。實作：
  `ai/services/chat_orchestrator.py`（含整輪時間預算的單一來源）。使用者確認／取消後的
  執行與紀錄在 `ai/services/consent_service.py`；每位使用者同時一輪（in-flight 鎖）與
  每分鐘限流在 `ai/services/turn_guard.py`；untrusted 資料（tool 結果、consent 紀錄）
  回灌與持久化前的 fence 包裝在 `ai/services/fencing.py`。AI provider 經
  `AIClient`/`Transport` seam 注入（生產：RequestsTransport；測試：ScriptedTransport）。

## 實體

- **OfficialBook（官方書目）**：依 ISBN 唯一的書目資訊（書名/作者/出版社/分類/封面）。
  多人的 SharedBook 可指向同一本。
- **SharedBook（分享書籍）**：某人實體的一本書，有 owner、keeper、狀態機
  （S/T/O/E/R…，django-fsm 管理）、流通性、最低信用等級。
- **BookPhoto（書況照片）**：附在 SharedBook 上的照片；面交照片（有 deal）
  存取受權限保護。
- **Deal（交易）**：两人之間對一冊 SharedBook 的互動，類型 LN/TF/RS/EX，
  狀態機 REQUESTED → RESPONDED → MEETED → DONE（可 CANCELLED），由
  django-fsm 管理。BR-3 ~ BR-12 為其業務規則編號。
- **交易當事人（deal party）**：與某筆 Deal 有關的三種人——applicant、
  responder、書籍 owner。書籍「目前的」keeper 不算（交易當下的持有者一定是
  applicant 或 responder；算進去會讓後來拿到書的人看到舊交易的私訊）。交易詳情與其子路由（非當事人一律 404）、
  交易留言、面交照片、API 交易可見範圍都用這一條規則。實作：
  `deals/rules.py::is_deal_party`（查詢集版本 `deal_party_q`）。
  能否執行特定動作（接受、取消、評價…）另有各自的規則。
- **LoanExtension（延長借閱）**：借閱者對 MEETED 交易的延期申請。
- **Rating（互評）**：交易完成後雙方互評。
- **Appeal（申訴）**：對交易糾紛的申訴流程。
- **TrustLevel（信用等級）**：由 trust_score 派生（0–3 級），影響可借冊數、
  借閱天數與編輯/切換書籍的權限。

## 慣例

- Service 層錯誤契約：失敗 raise `django.core.exceptions.ValidationError`
  （或 `PermissionDenied`），訊息為使用者可讀的中文；View 負責轉譯成
  messages / HTTP 回應。
- 狀態變更一律走 FSM transition（`protected=True`），禁止直接賦值 status。
