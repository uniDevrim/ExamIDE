# ExamIDE laboratuvar kurulumu

## Ubuntu ve Docker

Docker Engine, Buildx ve Compose eklentisini kurumun yerel Ubuntu sunucusuna kurun. Compose 2.24.4 veya üzeri gerekir. Hazırlık ve laboratuvar makinelerinde aynı Linux mimarisini kullanın. İlk sentetik provada varsayılan `runc` ile başlayın. [Docker Engine Ubuntu kurulumu](https://docs.docker.com/engine/install/ubuntu/)

- gVisor için `runsc` kurun, `sudo runsc install` ile izinli Docker bağlamında kaydedin ve Docker'ı yeniden başlatın. `docker info --format '{{json .Runtimes}}'` çıktısında `runsc` görünmelidir. Sonra `EXAMIDE_CONTAINER_RUNTIME=runsc` ile izole bir sentetik kurulumda üç dili ve politika denetimini çalıştırın. [gVisor kurulumu](https://gvisor.dev/docs/user_guide/install/)
- Rootless Docker kullanırken `docker context use rootless`, `EXAMIDE_DOCKER_SOCKET=/run/user/<uid>/docker.sock` ve cgroup v2 yetki devrini doğrulayın. Rootless profilde ayrıcalıklı portların yayınlanması için kurumun onayladığı yöntem veya mevcut HTTPS uç noktası gerekir. Bellek, CPU ve PID kotalarını canlı ölçün. [Docker rootless](https://docs.docker.com/engine/security/rootless/)
- Sistem daemon'unda `userns-remap` kullanıyorsanız Docker soketi için yalnızca `docker-proxy` servisine bir Compose ek dosyasında `userns_mode: host` verin. Veri ve yedek dizinlerinin eşlenmiş UID/GID 10001 ile yazılabildiğini sınayın. Arka uç ve runner servislerine Docker soketini bağlamayın. [Docker userns-remap](https://docs.docker.com/engine/security/userns-remap/)

## Çevrimdışı imajlar

İnternete bağlı hazırlık makinesinde proje kökünde imajları oluşturun. Aşağıda her iki makine de aynı proje adını kullanır.

```bash
docker compose -p examide build
docker image inspect exam-grader-iso --format '{{.Id}}'
docker image save -o examide-images.tar +  exam-grader-iso examide-backend examide-runner examide-docker-proxy examide-nginx
sha256sum examide-images.tar > examide-images.tar.sha256
```

Doğrulanmış kaynak ağacını, arşivi ve arşiv özetini laboratuvara aktarın. Dosya bütünlüğünü denetleyin ve imajı yükleyin. `EXAMIDE_GRADER_IMAGE_ID` değerini hazırlıkta kaydedilen kimliğe sabitleyin.

```bash
sha256sum -c examide-images.tar.sha256
docker image load -i examide-images.tar
docker compose -p examide config --quiet
docker compose -p examide up --no-build --pull never -d --wait
docker compose -p examide ps
```

Monaco ve çalışanları, Bootstrap, ikon yazı tipi ve uygulama kodu aynı kaynak üzerinden yüklenir. Metin sistem yazı tiplerini kullanır. Laboratuvar çıkış trafiği kapalıyken Windows istemcisinde geliştirici araçlarından bu isteklerin başarıyla tamamlandığını ve Monaco çalışanının başlatıldığını doğrulayın. [Docker imaj arşivi](https://docs.docker.com/reference/cli/docker/image/save/)

## HTTPS, ağ ve Windows istemcileri

Kurum DNS'inde laboratuvar adresini tanımlayın. Sertifikanın SAN adı tarayıcıdaki adla eşleşmelidir. Tam sertifika zincirini `fullchain.pem`, sunucu anahtarını `privkey.pem` olarak `EXAMIDE_TLS_DIR` dizinine yerleştirin. Windows makinelerine yalnızca güvenilen CA sertifikasını dağıtın. GPO uygulandıktan sonra öğrenci hesabıyla HTTPS zincirini denetleyin. [Windows sertifika dağıtımı](https://learn.microsoft.com/en-us/windows-server/identity/ad-cs/distribute-certificates-group-policy)

`.env` dosyasına birbirinden farklı oturum, yönetici ve grader sırları ekleyin. Araştırma açıksa ayrı bir `EXAMIDE_RESEARCH_KEY` kullanın. `EXAMIDE_LAB_BIND` öğrenci ağına bakan sunucu IP'si olmalıdır. Varsayılan yayın adresi `127.0.0.1` ve varsayılan port HTTPS 443'tür. HTTP yönlendirmesi gerekiyorsa `nginx/redirect.conf` dosyasının bir kopyasında `server_name` değerini sertifikadaki DNS adına ayarlayıp `EXAMIDE_REDIRECT_CONF` ile seçin. Başlatma komutuna `-f docker-compose.yml -f compose.redirect.yml` ekleyin.

TCP 443'ü öğrenci VLAN'ıyla sınırlayın. Yönlendirme etkinse TCP 80 için aynı kuralı uygulayın. Ağ kenarındaki erişim kontrolünü ayrı bir istemciden test edin. Docker yayın kurallarının UFW'den önce paketleri yönlendirebildiği kurulumlarda kurumun ağ güvenlik duvarını veya Docker'ın belgelenmiş filtreleme mekanizmasını kullanın. İstemcilerin dış ağ çıkışını kurum politikasıyla kısıtlayın. [Docker güvenlik duvarı kuralları](https://docs.docker.com/engine/network/packet-filtering-firewalls/)

Windows Atanmış Erişim ve Edge kiosk politikalarını ayrı bir öğrenci hesabına uygulayın. İzin verilen siteyi HTTPS sınav adresiyle, oturum kurtarmayı kurumun giriş prosedürüyle sınayın. Bir istemcide giriş, editör çalışanı, tam ekran olayları ve yeniden giriş yapabildiğinizi doğrulayın. [Edge kiosk kurulumu](https://learn.microsoft.com/en-us/deployedge/microsoft-edge-configure-kiosk-mode)

## Sınav öncesi denetim

1. Sunucu ve Windows istemcilerini aynı kurum NTP kaynağına bağlayın. Sunucuda `timedatectl status`, istemcide `w32tm /query /status` ile senkronizasyonu kontrol edin.
2. Disk alanını, sertifikayı, sabitlenmiş imajı ve sırları Ubuntu sunucusunda `sh bin/examide doctor --scope host` ile denetleyin. Bunun için proje Python ortamında `backend/requirements.txt` kurulu olmalıdır.
3. SQLite bütünlüğünü, grader sağlığını, hazır havuzu ve yerel varlıkları `docker compose -p examide exec -T backend examide doctor --scope service` ile denetleyin. Havuz henüz dolmadıysa yeniden çalıştırın. Gösterge panelindeki Ölçümler bölümünden kuyruk ve çalışma sürelerini kontrol edin.
4. Önceki oturumu kapatın. Yedek alanı için şifreli bir harici dizini arka uca yazılabilir olarak bağlayın ve `EXAMIDE_BACKUP_DIR` ile konteyner içi yolu verin. `grader_data` biriminde SQLite, WAL ve JSONL geçmişi bulunur. Yedek aralığı 60 saniye, varsayılan yedek adedi beştir. Disk doluluğu ve geri yükleme denemesi dahil bir prova yapın.
5. Hazırlanan JSON'u ve öğrenci listesini yükleyin. Referanslı soruları Sınav Oluşturma panelinde örnek girdilerle deneyin. Sentetik hesaplarla önizleme, taslak geri yükleme, sınav kapatma, not dışa aktarma ve oynatmayı sınayın. Öğrencilere erişim kodlarını ayrı ayrı iletin.

## Saklama ve imha

Saklama süresi son rapor tarihinden itibaren altı takvim ayıdır. Tamamlanan oturumun tarihini kurumun kayıtlarından alın. Araştırma çıktısı için ilk başarılı dışa aktarım tercihleri dondurur. ProgSnap2 varsayılan olarak HMAC-SHA256 takma adları kullanır. `subject_ids=sequential` seçeneği HMAC sırasından `OGR_01` biçiminde ad üretir. Çıktı, kaynakta ve örnek kimliklerinde bilinen liste verilerini ve IP adresi örüntülerini tarar. Serbest metni yayımlamadan önce yetkili araştırma ekibi ayrıca gözden geçirir.

İmha işlemi sırasında arka ucu ve yedek alan diğer işlemleri durdurun. Hostta birim ve yedek yollarını doğrulayın. Komutu ilk çalıştırmada etkilenecek kapsamı inceleyin.

```bash
docker compose -p examide stop backend
docker compose -p examide run --rm --no-deps backend python -m backend.retention +  --exam-id exam_123 --final-report 2026-01-31
```

Kuruma göre çıktıyı onaylayın ve aynı komuta `--apply` ekleyin. Bağlı yedek dizini varsa `--backup-dir /yedek` ekleyin. `--keep-grades` son notu, öğrenci numarasını ve not zamanlarını korur. Uygulama JSONL, oturum sınav dosyaları, SQLite kayıtları ve belirtilen SQLite yedeklerindeki o oturumun satırlarını temizler. Çıktıyı imha kaydı olarak saklayın. Çevrimdışı kopyalar, dışa aktarılmış arşivler, eski Nginx erişim ve hata günlükleri, Docker günlükleri ve ortam yedekleri için kurumun ayrı imha kaydını tamamlayın. Birden fazla oturum içeren günlüklerden diğer oturumları kaldırmadan önce erişim politikasını ve sürelerini inceleyin. Geçerli erişim günlükleri IP, yol ve kullanıcı aracısı toplamadan istek kimliğiyle ilişkilendirilir. Şifreli saklama alanının anahtarını yalnızca o anahtarı kullanan tüm oturumlar uygun olduğunda imha edin. HMAC anahtarının silinmesi dışa aktarılmış dosyaları ortadan kaldırmaz.
