# ExamIDE

ExamIDE, yerel laboratuvar ağında programlama sınavı düzenlemek ve Python, C++ ve C# cevaplarını değerlendirmek için kullanılan bir öğrenci editörü ve öğretim elemanı panelidir. Proje önerisinin geliştirme ve doğrulama takvimi [PLAN.md](PLAN.md) dosyasındadır.

## Kurulum

Docker Engine ve Docker Compose 2.24.4 veya üstünü kullanın. İmajları ve ön yüz paketlerini bağlantı açıkken hazırlayın. Yerel ağ oturumundan önce laboratuvar ana makinesinin dış ağ erişimini kurumun ağ yapılandırmasıyla sınırlandırın. Nginx laboratuvara HTTPS sunar. Arka uç, değerlendirme servisi ve Docker vekili ayrı iç ağlarda çalışır.

Ubuntu kurulumu, çevrimdışı dağıtım, Windows istemcileri, `examide doctor` ve veri saklama adımları için [laboratuvar kurulum kılavuzuna](docs/LAB_SETUP.md) bakın.

Kökteki `.env` dosyasına laboratuvar arayüzünün IP adresini ve birbirinden farklı üç rastgele değer ekleyin. Her değer için `python -c "import secrets; print(secrets.token_urlsafe(32))"` komutunu ayrı ayrı çalıştırabilirsiniz. Kurumun laboratuvar tarayıcılarında güvenilen sertifikayı ve anahtarını `EXAMIDE_TLS_DIR` dizinine `fullchain.pem` ve `privkey.pem` adlarıyla yerleştirin. Öğrencilerin kullanacağı HTTPS adresinin adı sertifikayla eşleşmelidir.

```dotenv
EXAMIDE_LAB_BIND=192.168.1.20
EXAMIDE_TLS_DIR=./nginx/tls
SECRET_KEY=<uzun-rastgele-oturum-anahtari>
EXAMIDE_ADMIN_TOKEN=<ogretim-elemani-giris-kodu>
EXAMIDE_GRADER_TOKEN=<ayri-ic-degerlendirme-anahtari>
EXAMIDE_SQLITE_SYNC=FULL
EXAMIDE_EXECUTION_STRATEGY=warm-batch
```

```bash
docker compose build
docker compose up -d --no-build --pull never --wait
docker compose ps
```

Öğretim elemanı `/admin/login` sayfasına yönetici kodunu girer. Her oturumdan önce panelde bir UTF-8 CSV yükleyin. Sütunlar `student_no,first_name,last_name` olmalıdır. İndirilen erişim kodlarını öğrencilere ayrı ayrı iletin. Liste tekrar yüklenirse başlamamış oturumun kodları yenilenir. Sınav başladıktan sonra öğrenciler `/login` adresine öğrenci numarası ve erişim koduyla girer. Bağlantı kesilirse aynı kodla tekrar girebilirler. Yeni giriş öğrencinin önceki oturumunu kapatır. Yöneticiler 12 saat sonra yeniden giriş yapar. Yönetici API'si oturum iptalini ve sınav işlem günlüğünü destekler.

Sınav verisi `grader_data` adlı yerel Docker biriminde tutulur. Yükseltme öncesinde aktif oturumu kapatın ve birimi yedekleyin. Önceki kurulum veriyi root olarak yazdıysa, mevcut birimin `/app/grader` içeriğinin arka uç UID/GID 10001 tarafından yazılabilir olması gerekir.

Nginx, Monaco, Bootstrap, ikon yazı tipi ve JavaScript çalışanlarını yerel olarak sunar. Arayüz metni için sistem yazı tipleri kullanılır. Docker dışında geliştirirken `frontend-assets` dizininde `npm ci` ve `npm run build` komutlarını çalıştırın. Ardından proje kökünde `pip install -r backend/requirements.txt` ve `python run.py` çalıştırın. Yerel yönetici girişi için `EXAMIDE_ADMIN_TOKEN` ayarlayın. Yerel yürütme için Docker erişimi gerekir.

## Sınav tanımlama

[example-exam.json](example-exam.json) örneğinin yapısı korunur. Aynı JSON dosyası birden fazla oturumda kullanılacaksa `exam_id` alanını boş bırakın veya her oturuma farklı bir kimlik verin. Sayısal süre dakika olarak okunur. `MM:SS` ve `HH:MM:SS` biçimleri de desteklenir.

- `function_name` tanımlıysa test girdileri fonksiyon argümanları olarak alınır. Diğer sorularda girdi standart girdiye, cevap standart çıktıya yazılır. `expected` ve eski `output` alanları desteklenir.
- Testlerde `visible` alanı kullanıldığında yalnızca `visible: true` olan testler örnek ve önizleme olarak görünür. Bu alanı içermeyen sorularda ilk iki test görünür. Kalan testleri öğretim elemanı sonuç panelinde inceler. Soru puanı geçen test oranına göre hesaplanır. Sonuç panelinden notlar CSV olarak indirilebilir. Sonuç kaydı puanlama süresini ve tamamlanma zamanını içerir.
- İsteğe bağlı `shuffle_questions: true` ile öğrenci başına sabit bir soru sırası atanır.
- `resources` alanıyla sınava metin başvuruları eklenebilir. Örneğin `"resources": {"syntax": {"title": "Sözdizimi", "text": "..."} }`. Kaynak açma olayları öğretim elemanı panelinde görüntülenir.

Soru düzeyinde `variables` ile tam sayı aralıkları tanımlanabilir. Testlerde ayrı aralıklar ve `add`, `subtract`, `multiply` işlemleri kullanılabilir. Değişken adı tek başına kullanıldığında sayı olarak, daha uzun metnin içinde kullanıldığında metin olarak işlenir. Bu örnekte aday `n + offset` işlemini yazar.

```json
{
  "title": "Toplama",
  "description": "n değerine ${offset} ekleyin.",
  "points": 100,
  "function_name": "add_offset",
  "parameters": [{"name": "n", "type": "int"}],
  "return_type": "int",
  "run-time-limit": 5,
  "memory-limit": 128,
  "variables": {"offset": [2, 9]},
  "test-cases": [
    {"variables": {"sum": {"add": [1, "offset"]}}, "input": [1], "expected": "${sum}"},
    {"variables": {"sum": {"add": [2, "offset"]}}, "input": [2], "expected": "${sum}"},
    {"variables": {"n": [10, 90], "sum": {"add": ["n", "offset"]}}, "input": ["${n}"], "expected": "${sum}"}
  ]
}
```

Soru sırası ve soru değişkenleri oturum, öğrenci ve sunucu tohumuna bağlıdır. Önizleme ve final değerlendirmesi aynı değişkenleri kullanır.

- `question_pools` içinde her dizi bir soru yuvasıdır. Örneğin `[["A1","A2"],["B1","B2"]]` ile her öğrenciye iki havuzdan birer soru ve havuz dışındaki bütün sorular verilir. Aynı kimlik iki havuza eklenemez.
- Soru veya test değişkenleri için `{"type":"integer","min":1,"max":10}`, `{"type":"list","length":3,"min":0,"max":9}` ve `{"type":"string","length":5,"alphabet":"ABC"}` yazılabilir. Tam değişken başvurusu sayı, dizi veya dize türünü korur.
- `reference_solution` geçerli sınav dilindeki örnek çözümün kaynak kodudur. `expected` veya `output` bulunmayan testlerde çıktı yalıtılmış yürütmeyle üretilir. Açık bir referans testinin girdisi örneklerde gösterilir, beklenen çıktısı açık test çalıştırıldığında gösterilir. Sınav başladığında her referans çözüm bir örnek girdiyle sınanır. Öğretim elemanı aynı denetimi önceden Sınav Oluşturma panelinden çalıştırabilir.
- Soru düzeyindeki `shuffle_tests` sırayı karıştırır ve `hidden_case_count` seçilecek gizli test sayısını belirler. Açık testler korunur. Test başına isteğe bağlı `weight` oransal puanlamada kullanılır. `scoring` için `all_or_nothing` ya da `manual` seçilebilir.
- Sonuçlar paneli oturum seçimi, CSV ve XLSX, teslim oynatma ve gerekçeli not düzenlemeyi destekler. Bir düzeltmenin test numarası, JSON dosyasındaki test sırasına karşılık gelir. Elle verilen puanlar tekrar puanlamadan sonra da geçerlidir. Öğrenci tablosu etkin oturumda teslimi yeniden açma, taslağı teslim etme, oturumu kilitleme ve kod yenileme işlemlerini sunar.

## Yürütme ve kurtarma

Derleme 512 MiB bellek sınırı kullanır. Yürütme için her soruda 64–512 MiB arasında tam sayı bir `memory-limit` tanımlanabilir. Varsayılan 128 MiB'dir. Hazır yürütme havuzu varsayılan bellek profilini kullanır. Tek kullanımlık Linux konteynerlerinde ağ kapalıdır. Kök dosya sistemi salt okunurdur ve çalışma alanı sınırlıdır. Standart çıktı ve hata akışı toplam 1 MiB ile sınırlıdır. `EXAMIDE_EXECUTION_SLOTS` varsayılan olarak 4 yürütme yuvası açar. Her aşama varsayılan olarak bu sayıda hazır konteyner tutar. Genel havuz sayısını `EXAMIDE_POOL_SIZE`, aşama başına sayıyı `EXAMIDE_COMPILE_POOL_SIZE` ve `EXAMIDE_RUN_POOL_SIZE` ile ayarlayın. `EXAMIDE_COMPILE_SLOTS` eşzamanlı derlemeleri ayrıca sınırlayabilir. `EXAMIDE_GRADING_WORKERS` yürütme yuvası sayısı kadar işçiyle sınırlıdır. C# doğrudan .NET 8 Roslyn derleyicisini ve hazır çerçeve başvurularını kullanır.

Arka uç aynı anda 48 önizleme isteğine kadar kabul eder. Kalan 16 iş parçacığı otomatik kayıt ve sınav denetimi gibi istekler için kullanılabilir. Daha düşük bir sınır için `EXAMIDE_PREVIEW_SLOTS` ayarlanabilir. Bu sınır dolduğunda tarayıcı önizlemeyi sınırlı bir sıraya alır ve sıra konumunu gösterir. Kuyruk dolduğunda tarayıcı bekleyip yeniden dener. Öğretim elemanı panelindeki Ölçümler bağlantısı havuz, kuyruk, derleme, yürütme ve puanlama verilerini gösterir.

Fonksiyon sürücüleri sonuç çerçevesini nonce ve fd 3 üzerinden iletir. Kod ve sürücü aynı süreçte çalıştığından bu kanal, öğrenci kodunun davranışını doğrulamaz. Girdiler standart girdiden sağlanır. `warm-batch` stratejisinde bir sorunun fonksiyon testleri toplu çalışır. Grup sonuç üretemezse final değerlendirmesi testleri ayrı konteynerlerde tekrarlar ve aynı derleme çıktılarını kullanır. Standart girdi ve çıktı soruları her test için ayrı çalışır. Beklenen değerler, karşılaştırma ve puanlama Flask uygulamasında kalır.

Docker soketini yalnızca politika vekili bağlar. Vekil, konteyner oluşturma isteklerini onaylı profille karşılaştırır, yerel derleyici imajını SHA-256 kimliğine sabitler ve yaşam döngüsü ile yürütme işlemlerini yalnızca kendi Compose projesinin konteynerlerine iletir. `EXAMIDE_GRADER_IMAGE_ID` ile dağıtımdan önce kaydedilen kimliği zorunlu tutabilirsiniz. İmaj değişiminde vekili yeniden oluşturun. `EXAMIDE_CONTAINER_RUNTIME` varsayılan olarak `runc` kullanır. Linux ana makinesinde gVisor kurulduğunda `runsc` ile ayrı doğrulama yapın. Rootless Docker için `EXAMIDE_DOCKER_SOCKET` değerini daemon kullanıcısının Unix soketine yönlendirin ve cgroup sınırlarını denetleyin. Daemon `userns-remap` kullanıyorsa Unix soketine erişim için yalnızca vekil servisine Compose ek dosyasında `userns_mode: host` verilebilir. Her iki kurulumda canlı politika denetimini çalıştırın.

`/work` ve `/tmp` bellek kotasına dahil tmpfs alanlarıdır. CoreCLR, yazılabilir ve çalıştırılabilir sayfaları ayrı eşlemek için büyük bir seyrek dosya ayırır. Dosya boyutu limiti bu ayırmaya izin verir. Bellek ve tmpfs kotaları gerçek veri yazımlarını sınırlar. [CoreCLR dosya boyutu açıklaması](https://github.com/dotnet/runtime/discussions/81752)

Tarayıcı değişen cevapları 10 saniyede bir ve soru değiştirirken kaydeder. Sınav durduğunda, sona erdiğinde veya sayfa kapanırken son bir kayıt isteği gönderir. Son düzenlemeler geçici olarak tarayıcıda kalır ve tekrar bağlanınca gönderilir. Sınavın durumu, duraklatma zamanı, öğrenci kodu ve puanlama kuyruğu SQLite WAL ile disk üzerinde tutulur. Sunucu son kaydedilen sınavı açılışta yükler. Sınav kapanmadan önceki son düzenlemeler için varsayılan 15 saniyelik kayıt süresi tanınır. `EXAMIDE_SAVE_GRACE_SECONDS` bu süreyi ayarlar. Süre dolunca henüz teslim etmemiş öğrencilerin son kayıtları sıraya alınır. Zamanlayıcı, aktif sınav sırasında sunucu kapalı kaldığında duvar saatiyle ilerler. Duraklatılmış sınavın süresi sabit kalır.

`EXAMIDE_AUTO_PAUSE_ON_RESTART=1`, arka uç yeniden açıldığında aktif sınavı son kaydedilen çalışma zamanında duraklatır. Bu seçenek açıkken çalışma zamanı yaklaşık iki saniyede bir SQLite'a yazılır. Öğretim elemanı panelden sınavı devam ettirebilir. Sınav Kontrolü panelinde bir öğrenci numarası girerek o öğrenciye veya alanı boş bırakarak tüm sınıfa ek süre verilebilir. Bir öğrencinin kişisel süresi dolduğunda yalnızca o öğrencinin editörü kapanır. Son kayıt süresi dolunca cevapları değerlendirmeye alınır.

`EXAMIDE_BACKUP_DIR` yazılabilir bir dizin olarak ayarlanırsa arka uç, aktif sınav sırasında her 60 saniyede bir SQLite çevrimiçi yedeği alır, bütünlüğünü denetler ve son beş kopyayı saklar. Compose kurulumunda bu dizini arka uç servisine bir ek birim olarak bağlayın. Son başarılı yedek zamanı TimeMachine panelinde görünür.

SQLite dosyası zarar görürse, arka uç durdurulduktan sonra aynı açık sınavı içeren tutarlı bir SQLite yedeğinin kopyasını hazırlayın. Ayrı yedek almaya SQLite `.backup` komutunu veya Python SQLite backup API'sini kullanın. JSONL dosyalarını ayrı bir yerel yedek konumunda saklayın. Şu komutu önce önizleme için, ardından sonucu doğrulayıp `--apply` ile çalıştırın. İncelenen kopyayı etkin veritabanı olarak kullanmadan önce mevcut veritabanını ve WAL dosyalarını arşivleyin.

```bash
python -m backend.recover_drafts --database /recovery/timemachine.db --history /recovery/history --exam-id exam_123
```

Kurtarma, yedekteki oturum, öğrenci listesi, izin ve puanlama bilgilerini kullanır. Daha yeni JSONL taslakları ve boşaltılan cevaplar geri eklenebilir. Eski JSONL kayıtlarında taslağa uygulanma bilgisi bulunmayan test ve çalıştırma kayıtları atlanır.

## İnceleme ve araştırma

Öğretim elemanı kod karelerini oynatabilir ve pano, odak, tam ekran, pencere boyutu, düzenleme ve yazma hızı olaylarını inceleyebilir. Ayrı düzenleme kayıtları, eklenen ve değiştirilen karakter sayıları ile düzenleme zamanını tutar. Süreç İncelemesi panelinden olaylar öğrenci bazında sıralanabilir ve ilgili kod karesine gidilebilir. Bu olaylar puanlamayı etkilemez. Yeni sınavlarda varsayılan eşikler 100 karakter ve dakikada 400 karakterdir. `EXAMIDE_REVIEW_BLOCK_SIZE` ve `EXAMIDE_REVIEW_CHARS_PER_MINUTE` sunucu varsayılanlarını belirler. Öğretim elemanı eşikleri sınav bazında değiştirebilir.

Sınavın son kayıt süresi dolduğunda Kod Benzerliği paneli aynı soruya ve dile ait teslimlerin parmak izlerini karşılaştırır. Karşılaştırma yorumları, değişken adlarını ve başlangıç şablonundaki satırları ayıklar. Öğretim elemanı eşleşen cevapları yan yana inceleyebilir. Benzerlik puanı inceleme içindir. [Winnowing parmak izi yöntemi](https://theory.stanford.edu/~aiken/publications/papers/sigmod03.pdf)

Kurumun araştırma izni ve bilgilendirilmiş gönüllü olur süreci hazır olduğunda, sınavda `research_opt_in: true` ve sunucuda en az 32 karakterlik ayrı bir `EXAMIDE_RESEARCH_KEY` tanımlayın. Kurumun onayladığı metinleri sınav JSON dosyasındaki `integrity_disclosure` ve `research_disclosure` alanlarına ekleyin. `consent_version` ile metin sürümünü belirtin. Sınav kuralları editör açılmadan önce gösterilir ve öğrenci menüsünden tekrar açılabilir. Araştırma tercihi sınava katılımı ve notu etkilemez. Sınav kapandıktan sonra öğretim elemanı sonuç panelindeki ProgSnap2 düğmesi, yalnızca kabul eden katılımcıların verilerini dışa aktarır. Arşivde doğrudan kimlik ve IP sütunları yer almaz. Kaynak koduna yazılmış kişisel bilgiler ayrıca gözden geçirilmelidir. Arşiv takma adlandırılmış veridir ve araştırma ekibinin yetkilendirdiği yerel ortamda tutulur. [ProgSnap2 veri biçimi](https://github.com/CSSPLICE/progsnap2)

## Doğrulama ve deneyler

```bash
python -m unittest discover -s tests -v
docker compose -p examide-repair-smoke -f docker-compose.yml -f tests/compose.smoke.yml up --build -d --wait
docker compose -p examide-repair-smoke -f docker-compose.yml -f tests/compose.smoke.yml exec -T runner python -m tests.audit_sandbox
python tests/live_smoke.py http://127.0.0.1:5083 --languages python cpp csharp --research
python tests/benchmark.py performance http://127.0.0.1:5083 python warm-batch --clients 10 --output run.csv
python tests/grade_benchmark.py http://127.0.0.1:5083 --clients 90
python -m tests.review_scenarios
```

Canlı testlerde sentetik Compose kurulumunu kullanın ve `EXAMIDE_ADMIN_TOKEN=smoke-only-examide-admin-code` değerini test kabuğuna ekleyin. Yük deneyi, komut satırındaki stratejiye karşılık gelen `EXAMIDE_EXECUTION_STRATEGY` ile başlatılmış sunucuda çalıştırılır. 10, 30, 60 ve 90 istemcili her hücrede varsayılan olarak üç ısınma ve 30 ölçüm turu vardır. Sınır açıkken `--rate-limit on` kullanın. Etkisini karşılaştırmak için sentetik kurulumun Compose komutuna `-f tests/compose.unlimited.yml` ekleyin ve testi `--rate-limit off` ile başlatın. Bu ek yapılandırma yerel sentetik ortam içindir. `--docker-project` etkin bir sentetik Compose projesinin CPU ve bellek örneklerini CSV'ye ekler. `python tests/factorial.py --output factorial.csv --docker-stats` ayrılmış bir Compose projesinde tüm hücreleri tek CSV'ye yazar.

Playwright ve Chromium kuruluysa tarayıcı regresyon testi `node tests/browser_smoke.cjs http://127.0.0.1:5083` komutuyla çalışır. Ayrı bir dizindeki `playwright-core` paketi için `EXAMIDE_PLAYWRIGHT_PACKAGE` ile paket yolunu belirtin. `EXAMIDE_SMOKE_COMPOSE_OVERRIDE=tests/compose.smoke.yml` ile test arka uç konteynerini yeniden oluşturur ve Nginx üzerinden kayıtlı taslağı doğrular.

`python tests/analyze_runs.py cold.csv warm-single.csv warm-batch.csv` aynı dil, istemci sayısı ve hız sınırı koşulundaki turları karşılaştırır. Çıktı istek durumlarını ve hata sayısını, başarılı isteklerin gecikmeleri için de bootstrap aralıklarını, Cliff's delta ve Holm düzeltmeli permütasyon testi değerlerini içerir.

```bash
python tests/benchmark.py checkpoint http://127.0.0.1:5083 --clients 60 --output acknowledged.json
python tests/benchmark.py recover http://127.0.0.1:5083 --input acknowledged.json
python tests/fault_injection.py --output fault-injection.csv
```

İki komut arasında ayrılmış test sunucusunda planlanan kesintiyi uygulayın. Çıktı dosyası sentetik erişim kodları içerir ve test tamamlandığında silinebilir. `NORMAL` ve `FULL` modları ayrı ölçülür. Anlık görüntü geri yükleme oranı, test isteği gecikmeleri ve hata yanıtları gözlemlenebilir. İnceleme kuralları için sentetik senaryo komutu ayrı kalibrasyon ve doğrulama bölümlerinde kesinlik, duyarlılık ve F1 verir. Faktöriyel deney, güç kesintisi benzetimi, etik izin ve gerçek öğrenci pilotu tamamlandığında sonuçlar [PLAN.md](PLAN.md) ölçütlerine göre raporlanır.
