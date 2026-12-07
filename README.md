# Video İndirici

Instagram, X (Twitter) ve TikTok linklerinden videoyu **en yüksek kalitede mp4** olarak indirir.

- Linki yapıştırınca indirme **otomatik** başlar
- **"Son kopyalanan linki yapıştır"** butonu panoyu okuyup hemen indirir
- İndirme bitince **Paylaş** butonu telefonun paylaşım menüsünü açar (WhatsApp, Instagram vb.)

## Neden sunucu gerekiyor?
Bu platformlar videoları doğrudan tarayıcıdan indirmeye izin vermez. Bu yüzden arkada
[yt-dlp](https://github.com/yt-dlp/yt-dlp) + ffmpeg çalıştıran küçük bir sunucu (`app.py`) var.

## Telefondan kullanmak için: yayına al (önerilen)
Telefondan kullanacaksan siteyi HTTPS'li bir adrese koymalısın (pano butonu ve paylaşım menüsü
ancak HTTPS'te çalışır). Docker destekleyen her servis olur; Render ile örnek:

1. Bu klasörü bir GitHub deposuna yükle.
2. [render.com](https://render.com) → **New → Web Service** → depoyu seç → **Runtime: Docker**.
3. Deploy bitince verdiği `https://...onrender.com` adresini telefonunda aç.
4. Safari'de **Paylaş → Ana Ekrana Ekle**, Chrome'da **Ana ekrana ekle** ile uygulama gibi kullan.

> Önemli: tek worker ile çalışır (Dockerfile'da ayarlı). Worker sayısını artırma, iş durumları bellekte tutulur.

## Bilgisayarında çalıştırma
```bash
# ffmpeg kurulu olmalı (ffmpeg -version ile kontrol et)
pip install -r requirements.txt
python app.py
# http://localhost:8080
```
`localhost` HTTPS sayılır, pano butonu çalışır. Aynı Wi-Fi'daki telefondan `http://192.168.x.x:8080`
ile açarsan pano butonu ve paylaşım menüsü **çalışmaz** (HTTP olduğu için); onun için yayına al.

## Instagram "giriş gerekiyor" derse
Instagram bazı videolar için giriş ister. Tarayıcıdan oturum açıp "Get cookies.txt" gibi bir
eklentiyle `cookies.txt` dışa aktar, sunucuya yükle ve `COOKIES_FILE=/app/cookies.txt` ortam
değişkenini ayarla. Kendi hesabının çerezlerini kimseyle paylaşma ve herkese açık bir sunucuya koyma.

## Güncel tutma
Platformlar sık değişir. Bir gün indirme bozulursa yt-dlp'yi güncelle:
`pip install -U yt-dlp` (Docker'da yeniden deploy etmek yeterli, `requirements.txt` her seferinde en yenisini çeker).

## Ayarlar (ortam değişkenleri)
| Değişken | Varsayılan | Anlamı |
|---|---|---|
| `PORT` | 8080 | Dinlenecek port |
| `MAX_CONCURRENT` | 3 | Aynı anda en fazla kaç indirme |
| `COOKIES_FILE` | – | Netscape biçiminde cookies.txt yolu |

Güvenlik: sunucu yalnızca instagram / x / twitter / tiktok adreslerini kabul eder, IP başına
10 dakikada 20 indirme sınırı vardır, dosyalar 15 dakika sonra silinir.

## Yasal not
Yalnızca kendi içeriklerini veya indirme izni olan videoları indir. Platformların kullanım
koşulları ve telif hakları senin sorumluluğundadır.
