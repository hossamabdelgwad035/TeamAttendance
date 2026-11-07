# Attendance operations

## إعادة تعيين كلمة مرور حساب موجود

للمشغّل المخول فقط، من طرفية تفاعلية في مجلد المشروع:

```powershell
.\venv\Scripts\python.exe -m flask --app app:create_app reset-user-password
```

راجع اسم قاعدة التطبيق والمضيف والمنفذ. للاتصال البعيد اكتب اسم القاعدة كاملًا
للتأكيد، وللمحلي أكد بنعم. قواعد الاختبار `teamattendance_test_` مرفوضة.
أدخل بريد الحساب وسبب العملية، ثم اكتب كلمة المرور الجديدة مرتين بإدخال مخفي
(12–128 حرفًا)، بلوحة مفاتيح إنجليزية ودون لصق. لا تضع كلمات مرور في سطر
الأوامر أو المحادثة ولا تكتب أسرارًا في السبب. يرفض الأمر الحساب المفقود أو
غير النشط ولا ينشئ أو يفعّل حسابات. يحفظ التعديل والتدقيق معًا، ويبطل الجلسات
السابقة ويلزم المستخدم بتغيير كلمة المرور عند الدخول القادم. لا يسجل التدقيق
كلمة المرور أو hash؛ يوضح أن المشغّل نفذ العملية دون جلسة مستخدم. لا يُشغّل
الأمر ترحيلات ولا يغير أدوار الحسابات أو الصلاحيات.

## ترقية قاعدة التطبيق قبل التهيئة الأولى

من طرفية تفاعلية داخل المشروع، بعد مراجعة إعداد اتصال التطبيق، وللاتصال البعيد:

```powershell
.\venv\Scripts\python.exe -m flask --app app:create_app app-db-upgrade --allow-remote
```

للاتصال المحلي احذف `--allow-remote`. يعرض الأمر اسم القاعدة والمضيف والمنفذ
فقط؛ للهدف البعيد اكتب اسم القاعدة كاملًا للتأكيد، وللمحلي أكد بنعم/لا.
لا تضع بيانات اعتماد في الأمر. يرفض قواعد `teamattendance_test_` دائمًا،
ويحذر من المنفذ 6543؛ يفضل اتصال مباشر أو session بدل transaction pooler.
يقبل قاعدة بلا مخطط التطبيق، أو مخططًا مكتمل الجداول بنسخة `0001_foundation`،
ويبلغ أن القاعدة محدثة عند `0002_defer_leave_request_fk`. يرفض الحالات
المجهولة أو الجزئية ولا يصلحها تلقائيًا. لا يعرض الأمر بيانات اعتماد ولا ينفذ
downgrade أو حذفًا أو تنظيفًا. يلزم امتلاك صلاحيات إنشاء مخطط التطبيق وكائناته
أو تعديل كائناته الحالية؛ لا يمنح الأمر أي صلاحيات. يحتفظ مسار الاختبارات
ببيئته وحاجزه دون تغيير. بعد نجاح الترقية فقط، شغّل `initial-setup` أدناه.

## التهيئة الأولى للحسابات وأنواع الإجازات

بعد إعداد اتصال التطبيق وتطبيق الترحيلات المعتمدة بإجراء مستقل، افتح طرفية
تفاعلية من مجلد المشروع وفعّل البيئة الافتراضية ثم نفّذ:

```powershell
flask --app app:create_app initial-setup
```

الأمر يستخدم إعداد اتصال التطبيق المعتاد؛ تأكد مسبقًا من أن الهدف هو قاعدة
التطبيق المراد تهيئتها. لا يشغّل ترحيلات ولا ينشئ قاعدة بيانات. لا تستخدم قواعد
التحقق المحتفظ بها. لا تضع كلمات المرور في الأمر أو تشاركها في المحادثة.

سيطلب تأكيد الهدف، ثم اسم قائد الفريق وبريده وكلمة مروره وتأكيدها، ثم نفس
البيانات للمدير (`director`). كلمات المرور مخفية ومن 12 إلى 128 حرفًا، ويلزم
تغييرها عند أول دخول. لكل نوع من السنوية والمرضية والعارضة وبدون أجر، يلزم
اختيار صريح لما إذا كان يخصم من رصيد الأيام ويتطلب شهادة طبية؛ لا توجد إجابة
افتراضية. هذه السياسة تخص الأنواع فقط؛ الإجازات بالساعات لا تخصم أيامًا.

بعد التأكيد النهائي تُحفظ جميع السجلات في معاملة واحدة. الإلغاء أو الفشل يلغي
المعاملة كاملة. يرفض الأمر العمل عند وجود أي حساب أو نوع إجازة، ولا يصلح
للإصلاح الجزئي أو إضافة حسابات لاحقة. يسجّل التدقيق التهيئة دون مستخدم مصطنع؛
حقل منشئ نوع الإجازة يشير إلى القائد الأول، ويبيّن سبب التدقيق أن العملية
نفذها مشغّل التهيئة دون جلسة مستخدم. يحتجز الأمر قفلًا على جدولي الحسابات
والأنواع طوال الإدخال؛ شغّله مرة واحدة قبل إتاحة التطبيق للفريق.

لا ينشئ الأمر موظفين أو سنة إجازات أو أرصدة أو جدول دوام. بعد الدخول، أنشئ
الموظفين وفعّل حساباتهم، واضبط السنة والأرصدة المعتمدة وجدول الدوام عبر المسارات
الموجودة؛ لا يفترض الأمر استحقاقًا سنويًا أو ينقل أرصدة.

The application uses Africa/Cairo via zoneinfo and pinned tzdata on Windows.
Regular and exceptional workdays start at 10:00 and end at 16:00 or 18:00.
Friday/Saturday require explicit exceptional-day approval. The first schedule
establishes a default from its effective date; later changes override one day.
Lateness is whole minutes AFTER the 15-minute grace period (10:16 = 1 minute).
Worked duration is elapsed check-in/check-out time, without an invented break or cap.

GPS uses one foreground getCurrentPosition call per action, maximumAge=0.
There is no geofence or accuracy-quality threshold. Bounds enforce the existing
numeric column capacities only. Browser capture timestamps must be timezone-aware
and within five minutes of the server clock. Permission denial/timeout never posts
coordinates. A five-minute session nonce prevents reuse of a successful submission.
User-agent/mobile detection is only a usability restriction. Neither browser GPS
nor a success flag can cryptographically attest the device or physical location;
an authenticated user controlling their client can spoof these claims.
Only authorized viewers get coordinate/map links; maps open on OpenStreetMap
explicitly, without a paid API, public location endpoint or background tracking.
Unverified device/browser text is recorded in the existing AuditLog JSON payload.

Original attendance events are immutable. Corrections change the record projection,
append correction_history and AuditLog, and never overwrite original GPS/events.
Unchanged minute-level edit fields preserve the original sub-minute timestamps.
An explicit, reasoned leader absence decision can supersede the record projection;
even then the original check-in/out evidence and before/after history remain intact.
Auto-checkout uses the original deadline as effective_at and the real execution time
as processed_at. Re-running maintenance cannot add a second checkout event.
Post-event schedule changes flag the record for review and retain original evidence.
Schedule changes also create existing LeaveImpactReview rows; leave balances and
immutable ledger entries are not recalculated or deducted automatically.

## Periodic processing (not installed or executed by this implementation)

See [the Arabic scheduling and safety guide](attendance-maintenance-ar.md) before
configuring any scheduler. Use `python -m app.local_maintenance` with its explicit
process-only approval/settings. It never loads dotenv or default application settings.
The default application's maintenance CLI fails closed; production scheduling needs
a separately reviewed explicit production entry point before activation.

The recommended frequency is every minute using a free scheduler such as Windows
Task Scheduler, only after approving isolated local runtime and secret injection.
The command processes all due open sessions and today's/yesterday's
missing-attendance cases. `--date YYYY-MM-DD` handles an explicit missed day.
It never deletes records. New accounts created after a workday ended are not given
historical missing-attendance cases automatically. Historical employment/role
eligibility is not inferred beyond the existing account metadata; cases are review
candidates, never automatic absences. No task, server setting or database was
configured as part of development. Offline tests mock persistence and do not
substitute for a later isolated PostgreSQL concurrency/integration test.
