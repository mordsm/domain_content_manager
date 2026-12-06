# מסמך התאמה הנדסי (שלב 1) — ספרים ויזואליים ב-Content Manager ואינטגרציה עם LLM Wiki

**תאריך:** 29 בנובמבר 2026  
**מאגרים שנבדקו בפועל:**
- `c:\workspace\domain_content_manager` (`http://127.0.0.1:8070`)
- `c:\workspace\llm_wiki`

---

## 1. רכיבים קיימים לשימוש חוזר (Existing Components for Reuse)

### ב-`domain_content_manager`:
1. **מודל `ContentRecord` ו-`ContentRelation`** (`app/db/models.py`):
   - מייצג את ישות ה-`Item` הקיימת במערכת.
   - שומר נתיבי קבצים מרובים ב-`source_url` (כמחרוזת בודדת או JSON Array של נתיבי `/data/uploads/...`) וב-`original_media_url`.
   - **שימוש חוזר:** `ContentRecord` ממשיך לתפקד כ-`Item` הקנוני ללא כל שינוי הרסני. כל אינפוגרפיקה קיימת או חדשה ב-`ContentRecord` מסונכרנת אוטומטית לטבלת `Infographic` מנורמלת ולטבלת הקישור `ItemInfographic`.
2. **אחסון קבצים סטטי `/data/uploads/`** (`app/api/main.py`, `app/api/routes.py`):
   - קבצי האינפוגרפיקה נשמרים פיזית פעם אחת בלבד תחת `data/uploads/` ומוגשים דרך `/data/uploads/<filename>`.
   - **שימוש חוזר:** שדה `asset_ref` בישות `Infographic` מצביע ישירות לנתיב הקנוני `/data/uploads/...` בלי לשכפל קבצים בין פריטים, ספרים או פרקים.
3. **טקסונומיית תחומים ותתי-נושאים** (`config/domains.yaml`, `app/services/config_service.py`):
   - מנהלת את עץ התחומים ותתי-הנושאים שלהם.
   - **שימוש חוזר:** משמשת להגדרת `scope` בהצעת ספר אוטומטית (`book-proposals`) ולזיהוי פערי ידע (`gap-analysis`) מול תתי-הנושאים המוגדרים בתחום.
4. **שירות ניתוח טקסט ומילות מפתח** (`app/services/llm_service.py`):
   - מחלץ מילות מפתח, צירופים (bigrams), תחומים ותתי-נושאים מתוך טקסט ותמלול.
   - **שימוש חוזר:** משמש כבסיס לשירות `InfographicAnalysis` (עם Cache מבוסס `(infographic_id, source_revision, content_hash, model_version)`).
5. **מנוע סנכרון Obsidian** (`app/domain/obsidian_sync.py`):
   - מייצא רשומות לתיקיית `vault/`, שמחוברת ב-Junction אל `c:\workspace\llm_wiki\10_Projects\domain_content_manager`.
6. **ממשק המשתמש הראשי ומציג המדיה במסך מלא** (`app/templates/index.html`):
   - כולל גלריית כרטיסים, סינון לפי תחום/תת-נושא, עריכת רשומה, ומציג אינפוגרפיקות במסך מלא (`#mediaStage`) עם זום וניווט מקלדת.

### ב-`llm_wiki`:
1. **ממשק הפורטל והטאבים** (`app/api/templates/index.html`, `app/api/routes.py`):
   - כולל סייר פתקים (`Note Inspector`), מפת קשרים (`Explorer`), וחיפוש היברידי (`HybridRAGService`).
   - **שימוש חוזר:** הוספת תמיכה חיה בצפייה בספרים ויזואליים, פרקים ואינפוגרפיקות ישירות מתוך המקור הקנוני ב-`domain_content_manager`, כולל קישורים עמוקים (`Deep Links`) וטיפול מבוקר באינפוגרפיקה שנמחקה או הועברה.

---

## 2. תוספות הכרחיות בלבד (Necessary Non-Destructive Schema & API Additions)

1. **`Infographic`** — ישות קנונית לכל אינפוגרפיקה (`id`, `asset_ref`, `title`, `description`, `revision`, `content_hash`, `primary_domain`, `sub_topics_json`, `tags_json`, `status`, `created_at`, `updated_at`).
2. **`ItemInfographic`** — קישור מנורמל בין `ContentRecord` (`item_id`) לבין `Infographic` (`infographic_id`) עם `sort_key`.
3. **`InfographicAnalysis`** — Cache מובנה לניתוח אינפוגרפיקה לפי `(infographic_id, source_revision, content_hash, model_version)`.
4. **`Book`** — ספר ויזואלי (`id`, `title`, `domain`, `scope_json`, `revision`, `status`, `created_at`, `updated_at`).
5. **`Chapter`** — פרק או תת-פרק בעץ הספר (`id`, `book_id`, `parent_id`, `title`, `goal`, `sort_key`, `coverage_status`, `is_skeleton`, `created_at`, `updated_at`).
6. **`BookEntry`** — שיבוץ אינפוגרפיקה בפרק (`id`, `book_id`, `chapter_id`, `infographic_id`, `sort_key`, `is_primary_occurrence`, `created_at`) — **ללא שכפול כותרת או תיאור**.
7. **`KnowledgeGap`** — פער ידע והמלצה לאינפוגרפיקה חסרה (`coverage_status` נפרד מ-`proposal_status`).
8. **`ChangeSet`** — הצעת שינוי מבוססת `base_revision` לתור האישורים (`draft` -> `pending_approval` -> `approved` | `rejected` | `stale`).
9. **`BookRevisionHistory`** — היסטוריית גרסאות של מבנה הספר לשחזור אטומי (Rollback).
10. **`UserReadingState`** — שמירת מיקום הקריאה האחרון בספר.
