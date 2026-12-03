<report id="otonom_b2b_whitelabel_manifest_v2" title="Otonom B2B Whitelabel Manifest Planı">

# Otonom B2B Whitelabel Manifest Planı

## Giriş / Yönetici Özeti

Otonom Whitelabel B2B platformunda, sistem bileşenlerindeki aksamalar doğrudan ciro kaybına ve ortak güveninin sarsılmasına yol açar. Dağıtık mimarilerde karşılaşılan temel problem, hata tespit edildiğinde başlatılan onarım süreçlerinin belirsiz şartlar nedeniyle başarısızlıkla sonuçlanması ve zincirleme çöküşlere neden olmasıdır. Gerçek anlamda güçlü bir otonom yapı; webchat modüllerinden arka plan teslimat işçilerine (delivery workers), dış dünya ağ kısıtlamalarından (IP ban, 429 rate limit, anti-spam WAF engelleri) CI/CD derleme hatlarına ve Oracle Cloud sunucu altyapısına kadar her katmanda deterministik bir Kapalı Döngü Kendi Kendini Onarma (Closed-Loop Self-Healing) mekanizması gerektirir.

Bu rapor, sistemsel ve dış kaynaklı tüm arızaların saniyeler içinde ve başarısızlık ihtimali olmaksızın çözülmesini sağlayan mimari ilkeleri, teorik temelleri ve uygulama stratejilerini tüm ayrıntılarıyla incelemektedir.

### İşletilmesi zorunlu dört operasyonel kural (bu sürümde kesin)

1. **Escrow kesinlikle kullanılmayacaktır.** Escrow.com Payoneer'a çıkış vermez ve Payoneer eski escrow hizmetini kapatmıştır. Ödeme yalnızca Payoneer bağlantısı ile alınır ve alıcı güvencesi SHA-256 NDA/MSA özeti, şeffaf 5.000 € fatura dökümü ve sözleşmesel koşullu SLA teslimat/iade garantisi üzerinden sağlanır. [cite: escrow_payoneer_discontinuation]
2. **Oracle Cloud Pay-As-You-Go (PAYG) katmanına geçilerek Always Free limitleri içinde $0 maliyetle çalışma.** PAYG, 7 günlük boşta kalma kaynaklı VM geri alımını devre dışı bırakır ve Compartment Quotas ile bütçe sınırları altında ek ücret oluşmaz. [cite: oracle_payg_always_free_docs] [cite: oracle_compartment_quotas_docs] [cite: reddit_payg_idle_2026]
3. **Birincil yapay zekâ motorunun harici bulut API'leri yerine yerel (llama.cpp / Ollama) olarak Ampere A1 üzerinde çalıştırılması.** Sıfır dış LLM API kota/ücret bağımlılığı, tam veri gizliliği. [cite: ollama_ampere_a1_3b_q4] [cite: llama_cpp_ampere_a1_neon]
4. **AB Yapay Zekâ Yasası Madde 50(1) uyumu.** Chat arayüzünde yapay zekâ bildirimi (AI disclosure) zorunludur; yerel LLM, müşteri sohbet verilerinin üçüncü tarafla paylaşılmasını ortadan kaldırır. [cite: eu_ai_act_article_50]


## 1. EK-7 Taslağının Mevcut Sistem Sabitleriyle Çakışma Analizi ve Düzeltmeler

| Madde | Sistem Sabiti | Çakışma | Düzeltme / Karar |
|---|---|---|---|
| 7.1 | SQLite WAL + atomik JSON/JSONL snapshot tek doğruluk kaynağı | Redis/RabbitMQ kararlı kuyruk olarak gösterilebilir | Redis/RabbitMQ yalnızca geçici taşıyıcı; tek doğruluk kaynağı her zaman SQLite WAL + atomik dosya durumu kalır |
| 7.3 | Ödeme garanti katmanı | Escrow önerisi | Escrow kesinlikle kullanılmayacaktır; Payoneer İşlem Kaydı + SHA-256 NDA/MSA + Sözleşmesel Koşullu SLA Teslimat Garantisi kullanılır [cite: escrow_payoneer_discontinuation] |
| 7.5 | financial_shock_card.py + diag_token entegrasyonu | Yerel LLM'e finansal karar bırakılmamalı | Finansal motor asla yerel LLM'e bırakılmaz; deterministik şablon/akış motoru kullanılır |

## 2. Ödeme Mimarisi: Escrow'un Kapsam Dışı Bırakılması ve Payoneer Süreç Gerçekleri

### 2.1 Escrow Kullanılmaması Kararı ve Üçlü Güvence Modeli

Escrow.com, Payoneer'a çıkış vermez ve Payoneer eski escrow hizmetini kapatmıştır. Bu nedenle projedeki herhangi bir aşamada (dahili veya harici) escrow kullanılmayacaktır. [cite: escrow_payoneer_discontinuation]

Üçlü güvence modeli şu üç pilar üzerine kuruludur:


## 3. Altyapı, Yerel Yapay Zekâ, Spam ve IP Ban Koruma Mimarisi

### 3.1 Oracle Cloud Pay-As-You-Go (PAYG) ile Always Free Sınırlarında Sıfır Maliyetli Çalışma ve Geri Alma Koruması

Oracle Cloud her zaman ücretsiz (Always Free) kaynakları, PAYG hesaplarına yükseltilse bile $0 tutarında tutar; yalnızca Always Free limitlerinin üzerindeki kullanım ücretlendirilir. [cite: oracle_payg_always_free_docs] PAYG'a yükseltilmek, Oracle'ın 7 günlük boşta kalan sunucu örneklerini otomatik olarak geri alma ilkesinden muaf tutar. [cite: reddit_payg_idle_2026]

Always Free sınırları şunları içerir: 2 OCPU / 12 GB RAM Ampere A1 örneği, 200 GB depolama, 10 TB aylık veri transferi. [cite: oracle_always_free_limits] PAYG hesaplarında bu limitler $0 maliyetle devam eder ancak Compartment Quotas ve Budget Alerts ile kesin bütçe sınırı ($0) koyulmalı, böylece kullanım asla ücretli kaynaklara dökülmez. [cite: oracle_compartment_quotas_docs]

`oracle-maintainer` adlı hafif bir sağlık/telemetri gözcüsü, CPU ve bellek kullanımını izler. PAYG'da idle reclamation devre dışı olduğu için bu daemon'ın temel görevi artık sunucuyu canlı tutmak değil, sağlık telemetrisini raporlamak ve kaynak tüketiminin Always Free sınırının altında kalmasını doğrulamaktır. Disk ve log rotasyonu ile depolama tavanı aşılmasını önler.

### 3.2 GitHub Actions Kota Yönetimi ve Kaos Dayanıklılık Kapıları (Resilience Gates)

GitHub Actions iş akışlarına entegre edilen Kaos Test adımlarında pytest test çatıları (pytest-disrupt, ordeal veya ChaosProxy) kullanılır. Test esnasında yapay aksaklıklar oluşturulur:
- Mikroservis çağrılarına 3000 ms yapay ağ gecikmesi eklenmesi,
- Dış web servislerden sahte HTTP 429 (Rate Limit) ve HTTP 403 (IP Ban) yanıtları üretilmesi,
- Veritabanı bağlantılarının rastgele koparılması,
- Asenkron işçi süreçlerine SIGKILL gönderilerek kilitlenme simülasyonu yapılması.

Resilience gates (dayanıklılık kapıları) adlı kontrol adımlarında, yapılan bir kod değişikliği sonucunda Devre Kesici anında açılmazsa, Retry-After başlığı doğru işlenmezse, IP banlama anında proxy rotasyonunu tetiklemezse veya systemd servisi zamanında toparlanamazsa, GitHub Actions derlemeyi anında başarısız ilan eder ve otomatik olarak son kararlı sürüme dönülür (rollback). [cite: pytest_disrupt_repo] [cite: chaosproxy] [cite: ordeal_chaos] [cite: github_actions_docs]

### 3.3 Yerel Yapay Zekâ Mimarisi (llama.cpp / Ollama on Ampere A1) ve Sıfır-Gecikme Devre Kesici

Birincil yapay zekâ motoru, harici bulut LLM API'leri (OpenAI, Anthropic, Gemini, xAI, DeepSeek) yerine Oracle Cloud Ampere A1 (Neoverse-N1, ARM64) üzerinde yerel olarak çalıştırılan **llama.cpp / Ollama** motorudur. Bu sayede sıfır dış LLM API kota/ücret bağımlılığı sağlanır. [cite: ollama_ampere_a1_3b_q4]

Donanım ve inference kısıtlamaları (2 OCPU / 12 GB RAM, Always Free limiti):
- Q4_K_M / Q4_0 nicelenmiş compact modeller tercih edilir (ör. 3B sınıf ~2.2–4 GB RAM; 7B–8B ~5 GB RAM sadece ayrılmış durumda).
- CPU-only ARM inference (llama.cpp / Ollama) NEON/dotprod komut setini kullanır; `--parallel 1` ve `asyncio.Semaphore(1)` veya `2` ile eşzamanlılık sınırlandırılır.
- `OLLAMA_HOST=0.0.0.0 / http://127.0.0.1:11434` ile IPv4 127.0.0.1 zorunlu kılınır; Oracle'ın varsayılan IPv6 `::1` bağlama tuzağı önlenir. [cite: llama_cpp_ampere_a1_neon]

Deterministik Finansal Kalkan ve Fallback:
- Yerel LLM yalnızca sohbet ikna/diyalog katmanında çalışır.
- `financial_shock_card.py` deterministik finans motoru, `diag_token` doğrulaması, DSR/MAP üretimi ve Payoneer linkleri asla yerel LLM'e bırakılmaz.
- Yerel LLM kuyruğu dolarsa, OOM/CPU daralması yaşanırsa veya yanıt süresi eşiği aşarsa devre kesici anında deterministik şablon/akış motoruna düşerek webchat'i hiç bekletmeden sürdürür. [cite: ollama_ampere_a1_3b_q4]

### 3.4 Günlük 100 Nokta Atışı Hedefleme ve 5 Aşamalı Dış Ağ Zırhı

Dış dünyayla etkileşim kuran Whitelabel pipeline ve scraper modüllerinin karşılaştığı en büyük risk, hedef sunucuların uyguladığı hız sınırları (rate limit), IP engellemeleri ve bot koruma duvarlarıdır (WAF). Bu tür aksamaların otonom sistemi kilitlenmeye sürüklememesi için beş aşamalı dış ağ savunma mimarisi uygulanır:

**1. HTTP 429 (Too Many Requests) ve Retry-After Protokolü:** Bir dış servisten 429 yanıtı alındığında, sistem anında koruma moduna geçer. HTTP 429 yanıtlarındaki Retry-After başlığı (saniye veya HTTP Tarihi cinsinden) ayrıştırılır. Eğer başlık mevcutsa, ilgili hedef sunucu için tüm işçi istekleri belirlenen süre kadar duraklatılır. Başlık bulunmuyorsa, rastgele sapma eklenmiş eksponansiyel geri çekilme algoritması devreye girer:

$T_{\text{wait}} = 2^{\text{attempt}} + \text{jitter}$


## 5. Deterministik Kapalı Döngü Kendi Kendini Onaran Sistem, İşletim Sistemi Gözetimi, Telemetri ve Kaos Mühendisliği

### 5.1 Kapalı Döngü Self-Healing İlkesi

Sistem; Gözlem (Observe), Teşhis (Diagnose), Karar (Decide), Eylem (Act) ve Doğrulama (Verify) safhalarini kesintisiz bir döngü halinde işletir. Bu döngünün deterministik olması için:

- Her arıza türüne karşılık gelen tekil ve doğrulanmış bir **Eylem Prosedürü (Action Playbook)** tanımlanır.
- Eylem tamamlandıktan sonra sistem, durumun düzeldiğini teyit eden bir **Doğrulama Adımı (Verification Step)** çalıştırır.
- Eğer eylem sorunu çözemediyse, sistem kör döngüye girmek yerine anında tanımlanmış **Varsayılan Durum (Fallback)** ve **İzolasyon (Bulkhead)** mekanizmalarına geçerek iş akışını kesintisiz devam ettirir.

### 5.2 Uygulama Katmanı Dayanıklılığı: Circuit Breaker, asyncio.TaskGroup ve httpx.AsyncClient

Devre Kesici deseni, elektrik devrelerindeki sigortalar gibi çalışarak başarısız servislere yapılan çağrıları kontrol altında tutan üç durumlu bir durum makinesidir:
- **Closed (Kapalı):** Sistem normal çalışır, tüm istekler geçer ve hatalar sayılır.
- **Open (Açık):** Belirlenen zaman penceresinde hata eşiği aşıldığında devre açılır. İstekler downstream servise gönderilmez; anında Fallback fonksiyonuna yönlendirilir.
- **Half-Open (Yarı-Açık):** İyileşme süresi dolduğunda sınırlı sayıda deneme isteği gönderilir. Başarılı olursa devre kapanır, hata alınırsa zamanlayıcı sıfırlanıp devre tekrar açık konuma geçer.

Doğru mimari sıralama: **Devre Kesici (Dış Katman) → Yeniden Deneme / Retry (İç Katman) → Asenkron Servis Çağrısı** şeklinde olmalıdır. Geçici ağ dalgalanmaları iç katmandaki yeniden denemelerle çözülürken, kalıcı arızalar dış katmandaki Devre Kesici tarafından saniyede kesilerek Fallback mekanizmasına aktarılır.

Python 3.11+ ile gelen `asyncio.TaskGroup` yapısı, asenkron uygulamalarda yetim görevlerin (orphan tasks) oluşmasını engeller. Alt görevlerden biri hata aldığında, TaskGroup diğer tüm kardeş görevleri anında iptal ederek bellek sızıntılarını önler ve P99 gecikme sürelerini düşürür. İstemci havuzlarının (`httpx.AsyncClient`) uygulama başlatılırken önceden ısıtılması (pre-warming) ve `asyncio.Semaphore` kullanımı, bağlantı kurulum maliyetlerini ortanda kaldırır.


### 5.3 İşletim Sistemi Gözetimi + Prometheus Histogram Telemetrisi

Linux ortamında çalışan servislerin dayanıklılığı, systemd birim dosyalarında `Type=notify` ve `WatchdogSec` parametreleri tanımlanarak sağlanır. Uygulama kodu içerisinden olay döngüsüne yerleştirilen periyodik bir görev, sistemin sağlıklı çalıştığını belirten `sd_notify("WATCHDOG=1")` sinyalini işletim sistemine iletir. Eğer uygulama döngüsü kilitlenirse, bu sinyal systemd daemon'ına ulaşmaz. Yapılandırılan süre dolduğu anda systemd servisi SIGKILL sinyali ile derhal sonlandırır ve temiz bir bellek durumuyla otomatik olarak yeniden başlatır. [cite: systemd_watchdog_docs]

Önemli ayrıntı: `sd_notify("WATCHDOG=1")` ana olay döngüsünden (main event loop) beslenmelidir; başka bir iş parçacığından sürekli besleme, kilitlenmiş asyncio döngüsünü maskeleyebilir ve systemd'nin gerçek kilidi fark etmesini engelleyebilir.

Telemetri için Prometheus **Histogram** türü tercih edilir (Summary yerine), çünkü Histogram metrikleri gözlem değerlerini kovalarda (buckets) toplayarak kümelenebilir ve esnek quantile hesaplamalarına olanak tanır. `prometheus-async` kütüphanesi, asenkron olay döngüsünün engellenmemesini sağlar. [cite: prometheus_async_lib]

Platformun P95 ve P99 gecikme değerleri Prometheus üzerinden PromQL ile hesaplanır:

$$P95 = \text{histogram\_quantile}\left(0.95, \sum \text{rate}(\text{http\_request\_duration\_seconds\_bucket}[5m]) \text{ by } (le)\right)$$

$$P99 = \text{histogram\_quantile}\left(0.99, \sum \text{rate}(\text{http\_request\_duration\_seconds\_bucket}[5m]) \text{ by } (le)\right)$$

Hesaplanan P99 gecikme değeri tanımlanan SLA sınırını (500 ms) aştığında veya HTTP 429/403 hata oranları yükseldiğinde, kapalı döngü karar mekanizması anında devreye girerek arka plan analitik işlerini askıyaır, proxy havuzunu yeniler veya trafiği Fallback kanallarına yönlendirir.

### 5.4 Sistem Geneli Kaos ve Dış Dünya Risk Matrisi

## 6. Uçtan Uca Canlı Senaryo Doğrulaması ve 2 Günlük Master Manifest

### 6.1 Uçtan Uca Canlı Senaryo Test Protokolü

1. **Keşif ve nitelendirme:** Lead keşfi yapılır, diag_token üretilir.
2. **Canlı webchat:** Yerel LLM sohbet katmanı ile müşteri etkileşimi başlar; AB Yapay Zekâ Yasası Madde 50(1) bildirimi arayüzde görünür.
3. **DSR/MAP üretimi:** Deterministik finans motoru ile DSR ve MAP belgeleri oluşturulur.
4. **Ödeme:** Payoneer Checkout / Request a Payment linki gönderilir (escrow kullanılmaz).
5. **Webhook teyidi:** Ödeme onayı webhook ile doğrulanır, teslimat motoru tetiklenir.
6. **Teslimat ve yenileme:** Rapor teslimi yapılır, aylık yenileme döngüsü hazırlanır.

### 6.2 En Az 2 Günlük (48 Saatlik) Master Manifest Koşum Planı

| Gün | Aşama | Amaç |
|---|---|---|
| Gün 1 | Kapalı döngü self-healing senaryoları (Gözlem → Teşhis → Karar → Eylem → Doğrulama) | Tüm arıza türleri tek seferde tetiklenip onarılır |
| Gün 1 | Chaos proxy testleri (3000 ms gecikme, sahte 429/403, DB kopması, SIGKILL) | GitHub Actions resilience gates doğrulanır |
| Gün 2 | Prometheus P99 < 500 ms SLA ölçümü | Telemetri ve histogram quantile doğrulanır |
| Gün 2 | systemd WatchdogSec + SIGKILL kurtarma testi | İşletim sistemi seviyesinde onarım onaylanır |
| Gün 2 | Payoneer ödeme akışı (webhook + teslimat) | Escrow'suz ödeme kanalı canlı test edilir |

### 6.3 Sıfır-Sahtekârlık Master Manifest Kapı Tablosu (G01–G10)

| Kapı | Kontrol | Kabul Kriteri |
|---|---|---|
| G01 | Escrow kullanım yok (kapas outside) | Hiçbir escrow modülü yok; yalnızca Payoneer linki [cite: escrow_payoneer_discontinuation] |
| G02 | Oracle PAYG + Always Free $0 | Compartment Quotas + Budget Alerts $0 cap aktif; idle reclamation devre dışı [cite: oracle_payg_always_free_docs] [cite: oracle_compartment_quotas_docs] |
| G03 | Yerel LLM Ampere A1 | llama.cpp / Ollama Q4_K_M 3B–7B; Semaphore(1); 127.0.0.1 IPv4 [cite: ollama_ampere_a1_3b_q4] |
| G04 | Fallback deterministik şablon motoru | LLM OOM/yavaşlama anında anında şablona düşer, webchat beklemez |
| G05 | Zero "escrow" sözcüğü | Tüm ödeme bölümlerinde escrow yok; Payoneer + SHA-256 NDA/MSA + 5.000 € fatura [cite: escrow_payoneer_discontinuation] |
| G06 | Circuit Breaker sıralaması | Devre Kesici → Retry → Asenkron Çağrı sırası korundu |
| G07 | systemd WatchdogSec + SIGKILL | Type=notify, sd_notify("WATCHDOG=1") ana loop'dan, kilitlenmede yeniden başlatma [cite: systemd_watchdog_docs] |
| G08 | 429/403/proxy/fingerprint dayanıklılığı | Retry-After, residential proxy rotasyonu, JA3/JA4, headless fallback |
| G09 | CI/CD Kaos Kapıları + Oracle PAYG + Local LLM SLA | pytest-disrupt/ChaosProxy/ ordeal geçti; PAYG $0 cap; yerel inference SLA uygun [cite: pytest_disrupt_repo] [cite: chaosproxy] [cite: ordeal_chaos] |
| G10 | Closed-Loop Observe→Diagnose→Decide→Act→Verify + Prometheus P99 ≤ 500 ms | Tüm safhalar tekil playbook ile; P99 histogram quantile 500 ms altında |


| Sistem Katmanı | Hata Senaryosu | Tespit Mekanizması | Otonom Onarım Mantığı | Deterministik Fallback Durumu |
|---|---|---|---|---|
| Webchat & Socket Servisi | Dış B2B entegrasyon zaman aşımı veya soket kopması | Async Timeout & Failure Rate Eşik Aşımı | Devre Kesici (Circuit Breaker) anında devreye girer, canlı soket long-polling moduna geçirilir | Önceden hazırlanmış statik mesajlar ve yerel önbellekteki veriler sunulur, mesajlar kuyruğa yazılır |
| Teslimat İşçileri | Asyncio Event Loop kilitlenmesi veya bellek sızıntısı | Systemd `sd_notify` Watchdog Sinyal Eksikliği (WatchdogSec) | Linux çekirdeği seviyesinde systemd, yanıt vermeyen işçiyi SIGKILL ile sonlandırıp anında yeniden başlatır | Mesaj kuyruğundaki (Redis/RabbitMQ veya kalıcı yerel kuyruk/SQLite WAL + outbox) işler kaybolmaz; yeni başlatılan işçi işlemi kaldığı yerden devam eder |
| Dış Dunia Pipeline (Rate Limit / HTTP 429) | Hedef sunucudan veya API gateway'den 429 Too Many Requests yanıtı | Status Code 429 ve Retry-After Header Analizi | Sunucunun bildirdiği Retry-After süresi kadar bekleme yapılır; yoksa jitter içeren eksponansiyel geri çekilme uygulanır | Hata veren istek kuyruga ertelenir; işçi durdurulmadan diğer hedef sunucu isteklerine devam eder |
| Dış Dunia Pipeline (IP Ban / HTTP 403) | IP adresinin karantinaya alınması veya WAF / Anti-Bot engeline takılması | Status Code 403 & Body içeriğinde "Access Denied / Captcha" tespiti | Engellenen proxy IP havuzdan karantinaya alınır; anında yeni konut tipi (residential) proxy rotasyonuna geçilir | Proxy havuzu tükenirse istek statik önbelleğe yönlendirilir ve Telegram üzerinden altyapı uyarısı üretilir |
| Anti-Spam / Fingerprint Maskeleme | Standart bot başlıkları (User-Agent eksikliği) nedeniyle isteklerin reddedilmesi | 403 Forbidden veya JS Challenge Tespiti | Dynamic Browser Fingerprint Motoru devreye girer; User-Agent, Sec-Fetch-* ve TLS fingerprint yenilenir | İlgili hedef sunucu isteği insan taklidi yapan headless browser motoruna devredilir |
| Yerel LLM (llama.cpp / Ollama) | OOM, CPU daralması veya yanıt süresi eşiği aşımı | CPU/RAM Eşik Analizi ve Yanıt Süresi İzleme | Devre kesici anında devreye girer, LLM istekleri durdurulur | Deterministik şablon/akış motoruna düşülerek webchat sürdürülür |
| JSON/SQLite WAL Bozulması | Veritabanı dosyası bozulması veya atomik yazım hatası | Checksum doğrulama ve WAL recovery kontrolü | Atomik yedekten geri yüklenir; bozuk dosya karantinaya alınır | Son bilinen iyi snapshot'tan devam eder |
| Outbound Bounce/Spam Artışı | E-posta geri dönüş oranı yükselmesi veya spam şikayeti | Bounce oranı ve şikayet eşiği analizi | Gönderim durdurulur; geçerli havuz filtrelenir | SPF/DKIM/DMARC yapılandırması yeniden doğrulanır; statik şablonla devam eder |
| Payoneer Mükerrer Webhook | Aynı ödeme webhook'unun birden fazla alınması | İşlem ID (idempotency key) izleme | İkinci ve sonraki webhook'lar yoksayılır | İlk onay baz alınarak tek seferlik teslimat tetiklenir |
| Oracle PAYG Kota / Disk / RAM | Always Free limitlerine yaklaşıldı veya aşıldı | Compartment Quotas + Budget Alerts ($0 cap) | Kaynak kullanımı sınırlandırılır; gereksiz servisler durdurulur | $0 bütçe kalır; ücretli kaynaklara sızıntı yok |
| GitHub Actions CI/CD Kaos Kapıları | Hatalı kod deployment'ı veya kaos testinin başarısız olması | Continuous Integration Gate (pytest-disrupt / Chaos Proxy) | GitHub Actions adımı derlemeyi durdurur ve anında önceki kararlı sürüme (Rollback) döner | Üretim ortamı hiç etkilenmez, mevcut kararlı sürüm kesintisiz hizmet vermeye devam eder |
| B2B API Gateway | Bağımlı microservice çökmesi veya 5xx HTTP Hataları | Prometheus P99 Latency & Failure Threshold | İstekler doğrudan devreden çıkarılır, downstream servise giden yük kesilir | Son kullanıcıya ve ortaklara anında önbellekten (stale cache) veya varsayılan yapıdan yanıt dönülür |


## 4. Dönüşüm Mimarisi, AB Yapay Zekâ Yasası Uyumu ve Teslimat Motoru

### 4.1 Yüksek Dönüşüm ve Kazanç Garantisi: Mikro-Geçiş Kalibrasyonu

Yüksek dönüşüm (50–80%+) mikroduyar geometrisine (engaged diagnostic → live webchat → closing with DSR/MAP & diag_token) uygulanır, cold email'e doğrudan değil. Yerel LLM + zero-timeout deterministic fallback + no-escrow Payoneer DSR/MAP + self-healing guarantees, yavaş yanıtlar, socket drops veya kırık ödema linklerinden kaynaklanan döküşleri ortadan kaldırır.

### 4.2 Çoklu Kiracı ve Kamara İzolasyonu (Multi-Tenant Bulkheading)

Whitelabel mimarisinde birden fazla B2B ortağı aynı altyapıyı paylaştığı için Kamara İzolasyonu (Multi-Tenant Bulkheading) uygulanmalıdır. Her Whitelabel müşterisine ait veri işleme süreçleri ve asenkron görev havuzları mantıksal olarak ayrılır. Bir ortağın entegrasyonunda yaşanan çökme veya IP banı, yalnızca o ortağa tahsis etmiş kaynakları etkiler; diğer ortakların akışı tamamen izole bir şekilde devam eder.

### 4.3 AB Yapay Zekâ Yasası Madde 50 ve Yerel Yapay Zekâ Gizlilik (CNIL / GDPR) Avantajı

Yerel LLM (llama.cpp / Ollama) Oracle Cloud Ampere A1 örneinde çalıştığından, müşteri sohbet verileri üçüncü taraf US LLM API'lerine gönderilmez. Bu, üçüncü taraf LLM DPA bağımlılığını ortadan kaldırır ve GDPR/CNIL uyumunu güçlendirir. [cite: cnil_gdpr_guidance] Ancak AB Yapay Zekâ Yasası Madde 50(1) kapsamındaki sohbet arayüzündeki yapay zekâ bildirim (AI disclosure) zorunluluğu devam eder. /operator insan devredevir (human handoff) yolu muhakkak tutulur. [cite: eu_ai_act_article_50]

### 4.4 Teslimat Motoru Kalitesi, Süre Sonu Pasif Mod ve Yenileme Döngüsü

Teslimat motoru, ödeme doğrulandıktan sonra aylık döngüde hizmet üretir ve yenilemeyi tetikler. Süre sonu pasif modunda, erişilemeyen dış kaynaklar kuyruğa alınır ve işçi durdurulmadan diğer hedeflere devam eder.

Böylece hedef sunucuyu istek yağmuruna tutan "thundering herd" etkisi engellenir.

**2. HTTP 403 (Forbidden) ve Akıllı Proxy Rotasyon Mimarisi:** HTTP 403 hatası bir hız sınırı uyarısı değil, erişim reddi ve kimlik engellemesidir. Sistem 403 uyarısı aldığında iki farklı karar alır:
- **IP Bazlı Engelleme:** Hata IP adresinden kaynaklanıyorsa, mevcut proxy adresi derhal karantina listesine alınır ve proxy havuzundan yeni bir yerleşim yeri (residential) proxy adresi tahsis edilir.
- **Oturum/Token Engelleme:** Hata oturum çerezlerinden (session cookies) kaynaklanıyorsa, proxy değiştirilmeden oturum sıfırlanır ve yeni kimlik doğrulama token'ı alınır.

Proxy havuzu tükenirse istek statik önbelleğe yönlendirilir ve Telegram üzerinden altyapı uyarısı üretilir.

**3. Anti-Spam ve Fingerprint Maskeleme:** Bot engelleme sistemleri (Cloudflare, Akamai vb.) standart HTTP istemci başlıklarını anında engeller. Otonom sistem, giden her HTTP isteinde dinamik olarak geçerli tarayıcı User-Agent dizilerini, Sec-Fetch-Dest, Sec-Fetch-Mode, Sec-Fetch-Site başlıklarını ve TLS parmak izlerini (JA3/JA4 fingerprints) rotasyona tabi tutarak isteğin gerçek bir insan davranışı olarak algılanmasını sağlar.

**4. Outbound Rate Limiter (Token Bucket / Semaphore):** Platformun dışarıya attığı istekler, asyncio.Semaphore ve Token Bucket algoritmaları ile hedef sunucu bazında önceden sınırlandırılır. Böylece 429 veya 403 hataları ortaya çıkmadan engellenir.

**5. Kademeli Hizmet Düşürme (Graceful Degradation):** Dış servis tamamen erişilemez hale gelirse, teslimat motoru süreci iptal etmez; yerel önbellekteki verileri veya sentetik analiz sonuçlarını devreye sokarak iş akışını tamamlar.


1. **SHA-256 NDA/MSA özeti:** Sözleşme ve gizlilik anlaşmasının SHA-256 hash özeti, taraflar arasında paylaşılır ve karşılaştırılarak belge bütünlüğü kanıtlanır.
2. **Şeffaf 5.000 € fatura dökümü:** Her ödeme için kesin, itemize edilmiş 5.000 € fatura dökümü sağlanır; gizli ücret yoktur.
3. **Sözleşmesel koşullu SLA teslimat/iade garantisi:** Hizmet teslimatı SLA koşullarıyla bağlanır; teslimat sağlanamazsa sözleşmesel iade garantisi devreye girer.

Ödeme kanalı yalnızca **Payoneer Checkout** ve **Payoneer Request a Payment** linkleridir.

### 2.2 Payoneer Checkout ve Request a Payment Teknik Entegrasyonu

Payoneer Checkout, müşteriye bir ödeme linki gönderilmesini sağlar; müşteri link üzerinden kart veya banka hesabı ile ödemeyi tamamlar. Request a Payment ise fatura tabanlı bir talep oluşturarak müşteriye e-posta üzerinden gönderilir. Her iki yöntem de:
- Webhook ile ödeme durumunun geri bildirimini destekler,
- İşlem kaydının SHA-256 imzası ile doğrulanmasını mümkün kılar,
- 5.000 € retainer tutarında tek seferlik veya aylık yenileme ödemesi kabul eder.

### 2.3 Havuzda Bekleme Süresi, Dönen Teminat ve Webhook Teyidi

Ödeme alındıktan sonra teslimat motoru tetiklenir. Payoneer webhook'ları, ödeme onayı anında sistemde tetikleme mekanizması olarak kullanılır. Webhook imzası (HMAC/SHA-256) doğrulanarak, sahte veya yeniden oynatılmış (replay) istekler engellenir. Dönen teminat (money-back guarantee), sözleşmede tanımlanmış koşullu SLA çerçevesinde belirli bir süre içinde geçerlidir.

