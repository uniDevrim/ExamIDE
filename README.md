# ExamIDE

ExamIDE, yerel laboratuvar ağında programlama sınavı düzenlemek ve Python, C++ ve C# cevaplarını değerlendirmek için kullanılan bir öğrenci editörü ve öğretim elemanı panelidir. Proje önerisinin geliştirme ve doğrulama takvimi [PLAN.md](PLAN.md) dosyasındadır.

## Kurulum

Docker Engine ve Docker Compose kullanın. İmajları ve ön yüz paketlerini bağlantı açıkken hazırlayın. Yerel ağ oturumundan önce laboratuvar ana makinesinin dış ağ erişimini kurumun ağ yapılandırmasıyla sınırlandırın. Yalnızca Nginx'in HTTP portu istemcilere açılır. Arka uç, Docker vekili ve öğrenci programları ayrı ağ sınırlarında çalışır.

Kökteki `.env` dosyasına laboratuvar adresini ve her kurulum için ayrı, kalıcı bir oturum anahtarı ekleyin.

```dotenv
BASE_URL=http://192.168.1.20
SECRET_KEY=<uzun-rastgele-oturum-anahtari>
EXAMIDE_SQLITE_SYNC=FULL
EXAMIDE_EXECUTION_STRATEGY=warm-batch
```

```bash
docker compose pull docker-proxy nginx
docker compose build
docker compose up -d --no-build --pull never
docker compose logs backend
```

Öğrenciler `BASE_URL/login` adresini kullanır. Öğrenci kimliği giriş formundan alınır ve gözetimli laboratuvar oturumunda doğrulanır. Öğretim elemanı bağlantısı arka uç başlangıç günlüğüne yazılır. Sınav verisi `grader_data` adlı yerel Docker biriminde tutulur. Var olan birimlerde yükseltmeden önce yedek alın. Önceki kurulum veriyi root olarak yazdıysa, mevcut birimin `/app/grader` içeriğinin arka uç UID/GID 10001 tarafından yazılabilir olması gerekir.

Monaco, Bootstrap, ikon yazı tipi ve JavaScript çalışanları yerel olarak sunulur. Arayüz metni için sistem yazı tipleri kullanılır. Docker dışında geliştirirken `frontend-assets` dizininde `npm ci` ve `npm run build` komutlarını çalıştırın. Ardından proje kökünde `pip install -r backend/requirements.txt` ve `python run.py` çalıştırın. Grader için Docker erişimi gerekir.

## Sınav tanımlama

[example-exam.json](example-exam.json) örneğinin yapısı korunur. Aynı JSON dosyası birden fazla oturumda kullanılacaksa `exam_id` alanını boş bırakın veya her oturuma farklı bir kimlik verin. Sayısal süre dakika olarak okunur. `MM:SS` ve `HH:MM:SS` biçimleri de desteklenir.

- `function_name` tanımlıysa test girdileri fonksiyon argümanları olarak alınır. Diğer sorularda girdi standart girdiye, cevap standart çıktıya yazılır. `expected` ve eski `output` alanları desteklenir.
- İlk iki test örnek ve önizleme olarak görünür. Kalan testleri öğretim elemanı sonuç panelinde inceler. Soru puanı geçen test oranına göre hesaplanır. Sonuç kaydı puanlama süresini ve tamamlanma zamanını da içerir.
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

## Yürütme ve kurtarma

Derleme 512 MiB, yürütme 128 MiB bellek sınırı olan tek kullanımlık konteynerler kullanır. Linux konteynerlerinde ağ kapalıdır. Kök dosya sistemi salt okunurdur ve çalışma alanı sınırlıdır. Standart çıktı ve hata akışı toplam 1 MiB ile sınırlıdır. `EXAMIDE_EXECUTION_SLOTS` eşzamanlı işleri, `EXAMIDE_POOL_SIZE` hazır konteyner sayısını ayarlar. Bunlar varsayılan olarak 4 ve her aşama için 3'tür.

Fonksiyon sürücüleri sonuç çerçevesini nonce ve fd 3 üzerinden iletir. Kod ve sürücü aynı süreçte çalıştığı için bu çerçeve bir güven sınırı sayılmaz. Girdiler standart girdiden sağlanır. Beklenen değerler, karşılaştırma ve puanlama sunucuda kalır. Docker soket vekili Docker kontrol ağına bağlı ayrıcalıksız bir servistir. Docker API yetkisi taşıdığı için bu ağa yalnızca dağıtımın güvenilen servislerini bağlayın. Docker Linux izolasyonu ortak bir çekirdeğe dayanır. Rootless Docker veya gVisor değerlendirmesi laboratuvar çalışmasının bir parçasıdır.

Tarayıcı değişen cevapları 10 saniyede bir kaydeder. Sınavın durumu, duraklatma zamanı, öğrenci kodu ve puanlama kuyruğu SQLite WAL ile disk üzerinde tutulur. Sunucu son kaydedilen sınavı açılışta yükler. Sınav bitince, istemci bağlantısı kesilmiş olsa bile kaydedilen cevaplar sıraya alınır. Zamanlayıcı, aktif sınav sırasında sunucu kapalı kaldığında duvar saatiyle ilerler. Duraklatılmış sınavın süresi sabit kalır. Son başarılı otomatik kayıttan sonraki düzenlemeler tarayıcı ya da ağ kesintisinde kaybolabilir.

## İnceleme ve araştırma

Öğretim elemanı kod karelerini oynatabilir ve pano, odak değişimi, ani kod ekleme ve yazma hızı olaylarını inceleyebilir. Bu olaylar puanlamayı etkilemez. Varsayılan eşikler 100 karakter ve dakikada 400 karakterdir. `EXAMIDE_REVIEW_BLOCK_SIZE` ve `EXAMIDE_REVIEW_CHARS_PER_MINUTE` ile değiştirilebilir.

Kurumun araştırma izni ve bilgilendirilmiş gönüllü olur süreci hazır olduğunda, sınavda `research_opt_in: true` ve sunucuda en az 32 karakterlik ayrı bir `EXAMIDE_RESEARCH_KEY` tanımlayın. Öğrenci menüsünden verilen araştırma tercihi sınava katılımı ve notu etkilemez. Sınav kapandıktan sonra öğretim elemanı sonuç panelindeki ProgSnap2 düğmesi, yalnızca kabul eden katılımcıların verilerini dışa aktarır. Arşivde doğrudan kimlik ve IP sütunları yer almaz. Kaynak koduna yazılmış kişisel bilgiler ayrıca gözden geçirilmelidir. Arşiv takma adlandırılmış veridir ve araştırma ekibinin yetkilendirdiği yerel ortamda tutulur. [ProgSnap2 veri biçimi](https://github.com/CSSPLICE/progsnap2)

## Doğrulama ve deneyler

```bash
python -m unittest discover -s tests -v
python tests/live_smoke.py http://localhost --languages python cpp csharp
python tests/benchmark.py performance http://localhost python warm-batch --clients 10 --output run.csv
python -m tests.review_scenarios
```

Canlı testler için `EXAMIDE_ADMIN_TOKEN` değerini çalıştıran kabuğa ekleyin ve sentetik bir deneme kurulumu kullanın. `live_smoke.py` ile araştırma dışa aktarımı da `--research` seçeneğiyle denenebilir. Yük deneyi argument olarak kaydedilen stratejiye karşılık gelen `EXAMIDE_EXECUTION_STRATEGY` ile başlatılmış sunucuda çalıştırılır. 10, 30, 60 ve 90 istemcili her hücrede varsayılan olarak üç ısınma ve 30 ölçüm turu vardır. Tek kaynak IP üzerinden yürütülen deneylerde Nginx hız sınırının etkisini ayrı ölçün. Grader performansını ölçen çalışmayı ayrılmış Linux ana makinesinde doğrudan backend hizmeti üzerinden yürütün.

Playwright ve Chromium kuruluysa tarayıcı regresyon testi `node tests/browser_smoke.cjs http://127.0.0.1:5083` komutuyla çalışır. Ayrı bir dizindeki `playwright-core` paketi için `EXAMIDE_PLAYWRIGHT_PACKAGE` ile paket yolunu belirtin. `examide-proposal-smoke` adlı sentetik Compose kurulumunun ek yapılandırma dosyası `EXAMIDE_SMOKE_COMPOSE_OVERRIDE` olarak verildiğinde test arka ucu yeniden başlatıp kayıtlı taslağı doğrular.

`python tests/analyze_runs.py cold.csv warm-single.csv warm-batch.csv` aynı dil ve istemci sayısındaki turları karşılaştırır. Çıktı bootstrap aralıklarını, Cliff's delta ve Holm düzeltmeli permütasyon testi değerlerini içerir. Bu analiz başarılı isteklerin gecikmesini kullanır. Hata oranlarını ham CSV dosyalarından ayrıca raporlayın.

```bash
python tests/benchmark.py checkpoint http://localhost --clients 60 --output acknowledged.json
python tests/benchmark.py recover http://localhost --input acknowledged.json
```

İki komut arasında ayrılmış test sunucusunda planlanan kesintiyi uygulayın. `NORMAL` ve `FULL` modları ayrı ölçülür. Anlık görüntü geri yükleme oranı, test isteği gecikmeleri ve hata yanıtları gözlemlenebilir. İnceleme kuralları için sentetik senaryo komutu ayrı kalibrasyon ve doğrulama bölümlerinde kesinlik, duyarlılık ve F1 verir. Faktöriyel deney, güç kesintisi benzetimi, etik izin ve gerçek öğrenci pilotu tamamlandığında sonuçlar [PLAN.md](PLAN.md) ölçütlerine göre raporlanır.
