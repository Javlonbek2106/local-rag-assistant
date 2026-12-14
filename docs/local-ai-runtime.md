# Faqat mahalliy AI runtime va Qdrant siyosati (M4.5, M4.5.1, M4.5.1.2, M4.5.1.5)

Kod: [rag/ollama_endpoint.py](../rag/ollama_endpoint.py) (qaror), [rag/llm.py](../rag/llm.py) (majburlash). Testlar: `tests/unit/test_ollama_local_only.py`, `tests/unit/test_ollama_policy_global.py`, `tests/db/test_ollama_policy_worker.py`, `tests/unit/test_ollama_tls_auth.py`, `tests/unit/test_local_only_network.py`, `tests/db/test_assistant_api.py`, `tests/integration/test_ollama_lan_real.py`. Sozlamalar namunasi: [.env.example](../.env.example).

## Qachon amal qiladi

**Har doim.** Ollama orqali yuboriladigan hamma ma'lumot shu siyosatdan o'tadi; uni o'chiradigan sozlama yo'q. Ilovada alohida "development rejimi" ham yo'q.

`RAG_ASSISTANT_ENABLED` faqat **funksiya holati**: yordamchi marshrutlarini yoqadi yoki yoqmaydi. U Ollama xavfsizligiga ta'sir qilmaydi: yordamchi o'chiq (standart) bo'lsa ham quyidagi qoidalar to'liq amal qiladi (M4.5.1.5; oldin faqat yoqilganda amal qilardi, [pastga qarang](#global-siyosat-yordamchi-holatidan-mustaqil-m4515)).

Qoidalar Ollama'ga ketadigan **hamma so'rovga** tegishli: indekslovchi worker (hujjat parchalarining embeddingi), `/api/ask`, `/readyz` va `/api/status` tekshiruvi, modellarni isitish, yordamchi rejasi va javobi, hujjat qidiruvi, SQL taklifi. Hammasi bitta joydan o'tadi ([rag/llm.py](../rag/llm.py)).

**[Qdrant siyosati](#qdrant-siyosati-m4512) ham har doim amal qiladi.**

## Siyosat

| Server | Ruxsat | Shart |
|---|---|---|
| Shu kompyuter: `127.0.0.0/8`, `::1`, `localhost` | ha, standart | `http` yoki `https`; token shart emas |
| Tashkilot LAN serveri | faqat aniq `manzil:port` ro'yxatda bo'lsa | **faqat `https`**, tekshirilgan sertifikat va **bearer token** |
| Ommaviy (Internet) manzil, host nomi | **hech qachon** | — |
| Bulut modeli | **hech qachon** | — |

Hamma tekshiruv server tomonida. Frontend yoki model endpoint, token yoki sertifikat sozlamasiga ta'sir qila olmaydi: bunday API yo'q.

## Server bind manzili va client manzili — ikki xil narsa

| Sozlama | Kim o'qiydi | Ma'nosi |
|---|---|---|
| `OLLAMA_HOST` | **Ollama serveri** (qaysi manzilda tinglaydi); ilova ham, agar `RAG_OLLAMA_URL` bo'sh bo'lsa | server uchun bind manzili |
| `RAG_OLLAMA_URL` | faqat ilova (local-only rejimda) | ilova **qayerga ulanadi**; berilsa `OLLAMA_HOST` e'tiborga olinmaydi |

Ilova `OLLAMA_HOST` dagi "hamma manzilda tingla" ko'rinishlarini **shu kompyuter** deb o'qiydi va ishga tushadi:

| `OLLAMA_HOST` | Ilova ulanadigan joy |
|---|---|
| `0.0.0.0`, `0.0.0.0:8001`, `:8001` | `127.0.0.1` (o'sha port) |
| `[::]`, `::` | `::1` |

`RAG_OLLAMA_URL=http://0.0.0.0:11434` esa **xato**: bind manzili borib bo'ladigan joy emas.

## A) Ollama shu kompyuterda (standart)

Hech narsa sozlash shart emas: `http://127.0.0.1:11434`. Windows'da Ollama serveri uchun `OLLAMA_HOST=0.0.0.0` tizim bo'yicha qo'yilgan bo'lsa ham ilova `127.0.0.1` ga ulanadi.

> `OLLAMA_HOST=0.0.0.0` **Ollama serverini** tarmoqqa ochadi (parolsiz va shifrsiz). Ilova buni to'sa olmaydi. Tarmoqqa ochish kerak bo'lmasa o'zgaruvchini olib tashlang.

Qo'shimcha manzil kerak bo'lsa: `RAG_OLLAMA_URL=http://127.0.0.1:11500`.

## B) Tashkilotning LAN serveri

Ollama'da **o'zida HTTPS ham, autentifikatsiya ham yo'q**. Shuning uchun model serverida Ollama faqat loopback'da tinglaydi, tarmoqqa esa **HTTPS + token tekshiradigan reverse proxy** chiqadi.

```
ilova kompyuteri  --https + Authorization: Bearer-->  model serveri: nginx :11443  --http-->  127.0.0.1:11434 Ollama
```

### 1. Model serveri

- Ollama **standart holda** (`127.0.0.1:11434`) qoladi. `OLLAMA_HOST=0.0.0.0` **qo'ymang**: aks holda proxy chetlab o'tiladi.
- `OLLAMA_NO_CLOUD=1` qo'ying va kim model o'rnata olishini cheklang.
- Firewall: proxy porti faqat ilova kompyuteriga ochiq bo'lsin.

### 2. Token

Kamida 32 bayt tasodifiy qiymat (hex):

```
python -c "import secrets; print(secrets.token_hex(32))"
```

Ilova qabul qiladigan shakl: 16–4096 ta `A-Z a-z 0-9 . _ ~ + / -` belgisi (oxirida `=` bo'lishi mumkin). Quyidagi nginx namunasi uchun **hex** ishlating (regex'da maxsus belgi yo'q).

`/etc/nginx/ollama-token.map` (faqat root o'qiydi: `chmod 600`), bitta qator:

```
"~^Bearer 4f1c...<64 ta hex belgi>...9a2e$" 1;
```

`~^...$` muhim: nginx `map` oddiy satrni **katta-kichik harfni farqlamasdan** solishtiradi, `~` regex esa farqlaydi.

### 3. HTTPS reverse proxy (nginx namunasi)

```nginx
# /etc/nginx/conf.d/ollama.conf (model serverida; Ollama 127.0.0.1:11434 da tinglaydi)
map $http_authorization $ollama_token_ok {
    default 0;
    include /etc/nginx/ollama-token.map;
}

server {
    listen 10.0.5.20:11443 ssl;
    server_name _;

    ssl_certificate     /etc/nginx/tls/ollama.crt;   # SAN ichida IP:10.0.5.20 bo'lishi shart
    ssl_certificate_key /etc/nginx/tls/ollama.key;
    ssl_protocols       TLSv1.2 TLSv1.3;

    allow 10.0.5.30;                                 # faqat ilova kompyuteri
    deny  all;
    client_max_body_size 64m;

    location / {
        if ($ollama_token_ok = 0) { return 401; }    # hamma yo'l, /api/version ham
        proxy_pass         http://127.0.0.1:11434;
        proxy_set_header   Host localhost:11434;     # tashqi host nomi Ollama'ga yuborilmaydi
        proxy_set_header   Authorization "";         # token proxy'da qoladi
        proxy_http_version 1.1;
        proxy_buffering    off;                      # javob oqim bilan keladi
        proxy_read_timeout 600s;
    }
}
```

`Host` ni `$host` qilib o'zgartirmang: faqat loopback'da tinglayotgan Ollama o'zi tanimaydigan host **nomini** 403 bilan rad etadi (Ollama 0.40.18 da o'lchangan: `localhost:11434` va xususiy IP qabul qilindi, `ollama.corp.example` 403).

`proxy_ignore_client_abort` ni yoqmang (standart `off`): ilova so'rovni bekor qilganda proxy Ollama bilan ulanishni ham yopishi va model to'xtashi kerak. Access log formatiga `$http_authorization` qo'shmang.

### 4. Sertifikat

Ilova sertifikatni **to'liq** tekshiradi: ishonchli zanjir, muddat va **IP manzil** (SAN ichida `IP:...`; faqat DNS nomli sertifikat rad etiladi, chunki ilova LAN serveriga manzil bo'yicha ulanadi).

**Tashkilotning xususiy CA'si** bilan (mavjud CA kaliti `ca.key`, sertifikati `ca.crt`), `ext.cnf` fayli:

```
subjectAltName=IP:10.0.5.20
basicConstraints=critical,CA:FALSE
keyUsage=critical,digitalSignature
extendedKeyUsage=serverAuth
subjectKeyIdentifier=hash
authorityKeyIdentifier=keyid
```

```
openssl req -new -newkey ec -pkeyopt ec_paramgen_curve:prime256v1 -nodes -keyout ollama.key -out ollama.csr -subj "/CN=ollama"
openssl x509 -req -in ollama.csr -CA ca.crt -CAkey ca.key -CAcreateserial -days 397 -out ollama.crt -extfile ext.cnf
```

Ilovaga CA **sertifikati** (kaliti emas) beriladi: `RAG_OLLAMA_CA_FILE=C:\...\org-ca.crt`. U berilsa **faqat shu CA** ga ishoniladi; berilmasa tizim sertifikat ombori ishlatiladi. O'z-o'ziga imzolangan sertifikat standart holda rad etiladi (uni ataylab `RAG_OLLAMA_CA_FILE` sifatida ko'rsatish — o'sha sertifikatga aniq ishonch bildirish). Fayl o'qilmasa ilova boshqa ishonch manbasiga **qaytmaydi**. CA fayliga kim yoza olsa, u serverni almashtira oladi: uni faqat o'qishga qo'ying.

Sertifikat tekshiruvini o'chiradigan sozlama **yo'q**.

### 5. Ilova kompyuteri

```
RAG_ASSISTANT_ENABLED=1
RAG_OLLAMA_URL=https://10.0.5.20:11443
RAG_OLLAMA_TRUSTED_ENDPOINTS=10.0.5.20:11443
RAG_OLLAMA_CA_FILE=C:\org\org-ca.crt
RAG_OLLAMA_TOKEN_FILE=C:\Users\<user>\AppData\Local\local-rag-assistant\secrets\ollama.token
```

Credential **bittasi** bilan beriladi:

- `RAG_OLLAMA_TOKEN` — qiymatning o'zi (masalan secret manager jarayon muhitiga qo'yadi). Muhit o'zgaruvchisi shu jarayonning bola jarayonlariga ham o'tadi.
- `RAG_OLLAMA_TOKEN_FILE` — fayl. Fayl **va uning papkasi** faqat ilova foydalanuvchisiga o'qiladigan (Windows: foydalanuvchi, SYSTEM, Administrators; Linux: papka 0700, fayl 0600), loyihadan tashqarida va link bo'lmasligi kerak, aks holda rad etiladi. Fayl nomi harf/raqam, `.`, `_`, `-` dan iborat. To'g'ri yaratish (token ekranga va buyruq tarixiga tushmaydi):

  ```
  python -c "from getpass import getpass; from rag import config; from rag.auth import secretfiles; secretfiles.write_secret('ollama.token', getpass('token: ')); print(config.SECRETS_DIR / 'ollama.token')"
  ```

  Docker/Kubernetes secret fayllari odatda hammaga o'qiladigan bo'ladi va **rad etiladi**: u yerda `RAG_OLLAMA_TOKEN` ishlating yoki faylni yopiq papkaga nusxalang.

Ikkalasi berilsa — xato. **Token almashtirish:** fayl har ulanishda qayta o'qiladi (qayta ishga tushirish shart emas); muhit o'zgaruvchisi uchun jarayonni qayta ishga tushiring.

**LAN serveri tokensiz, `http` bilan yoki ro'yxatsiz sozlansa ilova ishga tushmaydi.**

Tokenni ilova faqat **tekshirilgan HTTPS** ulanishning `Authorization` sarlavhasida yuboradi: u frontendga, modelga, jurnalga, audit yozuviga va xato matniga tushmaydi. Token berilgan server qaytargan xato matni ham ko'rsatilmaydi (proxy uni takrorlashi mumkin). `http` loopback'ga token **yuborilmaydi**.

## Ruxsat etilgan manzil yozuvlari

| Yozuv | Natija |
|---|---|
| bo'sh | `http://127.0.0.1:11434` |
| `127.0.0.0/8` dagi manzil, `::1`, `[::ffff:127.0.0.1]` | ruxsat (nom aniqlanmaydi) |
| `localhost` | faqat u aniqlanadigan **hamma** manzillar loopback bo'lsa; ulanish o'sha **manzilga** qilinadi (`https` da sertifikat `localhost` nomi uchun tekshiriladi) |
| `https://` + ro'yxatdagi aniq xususiy `manzil:port` | ruxsat (token bilan) |
| qolgan hamma narsa | **rad** |

Rad etiladi: boshqa **har qanday host nomi** (alias, `host.docker.internal`, `ollama.com`, `127.0.0.1.evil.example`), ommaviy va ro'yxatda yo'q xususiy manzillar, ro'yxatdagi manzilga `http`, link-local (`169.254.0.0/16`, `fe80::/10`), manzilning boshqa yozilishlari (`127.1`, `2130706433`, `0x7f.0.0.1`), `http`/`https` dan boshqa sxema, foydalanuvchi/parol, yo'l, so'rov, fragment, bo'sh joy, `\`, `%`. Port yozilmasa: `http` uchun 11434, `https` uchun 443.

Ro'yxatga faqat **aniq xususiy manzil va port** yoziladi (`10/8`, `172.16/12`, `192.168/16`, `fc00::/7`; IPv6 qavsda: `[fd00::5]:11443`). Nom, subnet, diapazon, `*`, portsiz yozuv va ommaviy manzil rad etiladi. Server doimiy manzilga ega bo'lishi kerak. CGNAT (`100.64.0.0/10`, masalan ayrim VPN lar) ro'yxatga kirmaydi. Nom bo'lmasa DNS so'rovi ham yo'q; yagona istisno `localhost`.

## Qachon tekshiriladi (chetlab o'tishga qarshi)

- **Ishga tushishda** (veb-server va worker, yordamchi yoqilganmi-yo'qmi): manzil, ishonchli ro'yxat, sxema, CA fayli, credential va ikki model nomi (`RAG_LLM`, `RAG_EMBED_MODEL`); yordamchi yoqilgan bo'lsa yana uchtasi (`RAG_ASSISTANT_PLANNER_MODEL`, `RAG_ASSISTANT_SYNTHESIS_MODEL`, `RAG_SQL_MODEL`). Xato bo'lsa jarayon sozlama nomi bilan to'xtaydi, worker esa **hech narsa qilmasdan** (bazaga ham, Qdrant'ga ham tegmasdan). (Server ishlab turishi shart emas: ulanish qilinmaydi.)
- **Har bir ulanishda qaytadan:** ish paytida o'zgargan manzil, CA yoki token keyingi ulanishda tekshiriladi.
- **DNS rebinding va manzil almashtirish:** tekshirilgan **manzilga** TCP ulanadi, nomga emas; TLS sertifikati o'sha sozlangan manzil (yoki `localhost`) uchun tekshiriladi.
- **Proksi va redirect:** `HTTP_PROXY` kabi sozlamalar qo'llanmaydi; redirect bajarilmaydi (xato).
- **Past darajaga tushish yo'q:** TLS yoki autentifikatsiya xatosida `http`, boshqa manzil, boshqa model yoki bulutga qaytilmaydi. 401/403 darhol rad, qayta urinish yo'q.
- TLS 1.2 va undan yuqori. `SSLKEYLOGFILE` e'tiborga olinmaydi.

## Xatolar va audit

| Holat | Ilovadagi kod (yordamchi javobi) | Xavfsizlik jurnali (`model_endpoint_refused`) |
|---|---|---|
| Manzil, sxema, ro'yxat, CA fayli, credential yoki model ruxsat etilmagan | `model_not_local` | `not_local` |
| Sertifikat yoki TLS xatosi (muddati o'tgan, ishonchsiz CA, o'z-o'ziga imzolangan, manzil mos emas) | `model_tls_failed` | `tls_failed` |
| 401 / 403 | `model_auth_failed` | `auth_failed` |
| Redirect | oddiy xato (`LLMError`) | `redirect_rejected` |
| Ulanib bo'lmadi (faqat yordamchi yoqiq bo'lganda) | `model_unavailable` | `connection_failed` |

Jurnalga **faqat** shu qat'iy so'z yoziladi (manzil, sertifikat matni, token yo'q). Aniq sabab (masalan `certificate has expired`) ilovaning oddiy jurnalida. **Hamma jarayon yozadi** (veb-server, worker, buyruq satri): ularning har biri o'z jurnalini birinchi rad etishda yaratadi; ulagich yoqilgan veb-server ulagichning o'z jurnalini ishlatadi. Bir jarayonda bir xil sabab daqiqada ko'pi bilan bir marta yoziladi. Yozib bo'lmasa, rad etish **o'zgarmaydi**; oddiy logga faqat sabab nomi chiqadi (istisno matni emas). Qdrant bilan **bir xil format va bir xil mexanizm** ([Audit](#audit-m4513)). `/readyz` rad etilganda `ollama: unreachable` (`degraded`) deydi, sababini oshkor qilmaydi.

### Token va server matni (M4.5.1.4)

> **Aniqlangan va tuzatilgan zaiflik.** Token yuborilgan serverga qarshi o'lchov (2026-12-02): **standart log darajasida ham 7 ta**, `http.client` debug yoqilganda **22 ta** holatda token logga, exception matniga yoki konsolga tushardi. Sabablari: `BadStatusLine`/`UnknownProtocol` serverning xom baytlarini matnga qo'yadi; `JSONDecodeError.doc` butun javobni ushlab turadi; xatolar `from error` bilan zanjirlanib `rag.health` WARNING logiga traceback bilan tushardi; `HTTPConnection.debuglevel` yoqilsa `print()` sarlavhalarni, `Authorization` ni ham, konsolga chiqarardi.

Endi (testda token oddiy, katta harfda, URL-kodlangan, `+`-kodlangan va JSON-escape qilingan ko'rinishlarda serverdan qaytariladi):
- ulanish va o'qish xatolari **turini saqlaydi, server matni va sabab zanjirisiz** qayta ko'tariladi (`__cause__` ham, `__context__` ham yo'q);
- noto'g'ri shakldagi javob (JSON emas) `JSONDecodeError`siz, "tafsilotlar yashirin" xatosi bilan tugaydi;
- token yuborilgan so'rovning xato matni va oqim ichidagi `error` satri **butunlay yashiriladi**;
- `http.client` ning debug chiqishi ilova ulanishlarida o'chirilgan (sinf darajasidagi sozlamadan qat'i nazar);
- hech narsa matndan token **qidirib** tozalanmaydi: serverning so'zlari umuman o'tkazilmaydi.

Chegara: modelning **javob matni** (`message.content`) o'zgarishsiz uzatiladi, chunki u foydalanuvchiga mo'ljallangan.

## Noto'g'ri sozlash holatlari

| Belgi | Sabab | Yechim |
|---|---|---|
| Ishga tushmaydi: `... bind address ...` | `RAG_OLLAMA_URL=http://0.0.0.0:...` | `127.0.0.1` yoki serverning o'z manzili |
| `... over https only` | LAN manzili `http://` bilan | `https://` va proxy |
| `... needs a credential` | LAN serveri tokensiz | token bering |
| `RAG_OLLAMA_TOKEN_FILE cannot be used (not_private)` | fayl yoki papka boshqalarga o'qiladi | yuqoridagi buyruq bilan yarating |
| TLS: `IP address mismatch` | sertifikatda `IP:` SAN yo'q yoki boshqa | sertifikatni qayta chiqaring |
| TLS: `unable to get local issuer certificate` | CA berilmagan yoki boshqa; yoki server oraliq sertifikatni yubormayapti | `RAG_OLLAMA_CA_FILE`; `ssl_certificate` ga to'liq zanjir |
| `HTTP 403` (`model_auth_failed`), token to'g'ri | `allow`/`deny` ilova manzilini to'syapti yoki Ollama `Host` nomini rad etyapti | `allow` manzili; namunadagi `proxy_set_header Host` |
| `HTTP 401` | token mos emas yoki map'da `~^Bearer ...$` shakli buzilgan | tokenni solishtiring |
| Javob bir bo'lakda, kech keladi | `proxy_buffering` yoqiq | `proxy_buffering off` |
| Indekslash `local-only` da model topilmadi deydi | model oldindan yuklanmagan | pastdagi "Oflayn rejim" |

## Bulut modellari

Mahalliy Ollama ayrim modellarni masofaviy xizmatga uzatishi mumkin, mahalliy ko'rinishdagi nom ostida ham. Shuning uchun:

1. `:cloud` / `-cloud` bilan tugaydigan nom rad etiladi.
2. **Matn yuborishdan oldin har safar** Ollama'dan `/api/show` bilan model so'raladi; javobda `remote_host` yoki `remote_model` bo'lsa matn **yuborilmaydi** (`model_not_local`). So'rov bajarilmasa ham yuborilmaydi (fail closed).
3. **Boshqa modelga yoki serverga qaytish yo'q.**

Qo'shimcha tavsiya (server tomonida, ilovadan mustaqil): Ollama serveri uchun `OLLAMA_NO_CLOUD=1`.

`remote_host`/`remote_model` bilan rad etish soxta server javoblarida sinalgan; haqiqiy bulut modeli bilan **sinalmagan** (buning uchun bulutga ulanish kerak bo'lardi). Haqiqiy mahalliy modellarda `/api/show` bu maydonlarsiz javob berishi va tekshiruv ularni o'tkazishi sinalgan.

## Oflayn rejim: o'rnatish va ish vaqti alohida

**O'rnatish (internet bor, bir marta):**

1. `pip install -r requirements.txt` (kerakli qo'shimchalar bilan).
2. `ollama pull bge-m3` va `ollama pull qwen2.5:7b` (LAN serveri bo'lsa — model serverida).
3. Tesseract va `tessdata` fayllari ([README](../README.md)).
4. **Hugging Face modellari** (Docling layout/jadval modellari, `BAAI/bge-m3` tokenizatori, ixtiyoriy reranker) — alohida buyruq bilan, **faqat shu buyruq uchun** ruxsat berib:

   ```powershell
   $env:RAG_HF_ONLINE = "1"
   .\.venv\Scripts\python.exe -m rag models download        # yoki: ... download tokenizer docling reranker
   Remove-Item Env:RAG_HF_ONLINE
   .\.venv\Scripts\python.exe -m rag models check           # tarmoqsiz: kesh yetarlimi?
   ```

   Buyruq qaysi model yuklanayotganini (`tokenizer (BAAI/bge-m3)`, `docling (Docling layout and table models)`, ...) va `huggingface.co` ga ulanishini boshida aytadi (`NETWORK: ...`), har bir so'rovni jurnalga yozadi. Hamma jarayonda `HF_HOME` (keshning joyi) bir xil bo'lishi kerak.

**Ish vaqti (har doim, yordamchi yoqilgan yoki o'chiq):** ilovaning hamma jarayoni (veb-server, worker, buyruq satri) `HF_HUB_OFFLINE=1`, `TRANSFORMERS_OFFLINE=1`, `HF_HUB_DISABLE_TELEMETRY=1` ni **majburan** qo'yadi (muhitda `0` yozilgan bo'lsa ham), hech qanday model kutubxonasi import qilinishidan oldin. Shu sababli `huggingface.co` ga **DNS so'rovi ham, ulanish ham bo'lmaydi**. Keshda yo'q model **yuklab olinmaydi**: indekslash aniq xato bilan to'xtaydi (`Model BAAI/bge-m3 is not in the local cache, and downloading is off ... python -m rag models download`). Worker tokenizator yo'q bo'lsa ishga tushishda to'xtaydi; Docling modeli yo'q bo'lsa PDF/rasm shu xato bilan "failed" bo'ladi.

**`RAG_HF_ONLINE`:** standart `0`. Faqat aniq `1` yuklashga ruxsat beradi, **faqat `python -m rag models download` buyrug'i uchun**; oddiy veb-server, worker va indekslash `RAG_HF_ONLINE=1` bo'lsa ham oflayn qoladi (ishga tushishda bu haqda ogohlantirish yoziladi). `0` yoki bo'sh — yo'q. **Boshqa har qanday qiymat** (`true`, `yes`, `2`, `01`, ...) **ham "yo'q"** hisoblanadi (fail-closed): yuklash buyrug'i `neither 0 nor 1` deb to'xtaydi, oddiy jarayonlar oflayn qoladi va ogohlantirish yozadi. Qiymatning boshidagi/oxiridagi bo'shliq e'tiborga olinmaydi.

Ollama modelni ish paytida o'zi yuklamaydi (ilova `/api/pull` chaqirmaydi).

### Hugging Face siyosatining isboti (M4.5.1.7)

Muhit o'zgaruvchisi o'rnatilganini tekshirish yetarli emas, shuning uchun jarayonlar **haqiqiy tarmoq kuzatuvi** ostida ishga tushiriladi: har bir nom qidiruvi (`getaddrinfo`, `gethostbyname`) va har bir TCP ulanishi (loopbackdan tashqari) jurnalga yoziladi (`tests/netwatch`). Natija:

- keshi bo'sh jarayon (yordamchi o'chiq **va** yoqiq): tokenizator, layout modeli, reranker yo'q — aniq xato, **0 nom qidiruvi, 0 ulanish**; `RAG_HF_ONLINE=1` va noto'g'ri qiymatda ham;
- worker (haqiqiy jarayon) keshsiz: ishga tushishda to'xtaydi, xato modelni va buyruqni aytadi, **0 / 0**; veb-server va `/readyz`: modelsiz ishlaydi, **0 / 0**;
- haqiqiy keshdagi modellar bilan hamma turdagi hujjat (md, txt, docx, xlsx, pptx, html, csv, matnli PDF, skaner PDF va rasm) indekslanadi: **0 / 0**; to'liq pipeline (worker + API + OCR) integration testlari ham **0** qator;
- haqiqiy yuklash (`models download tokenizer`): faqat `huggingface.co` ni qidiradi va uning `443` portiga ulanadi; undan keyin oflayn `models check` va indekslash **0 / 0**;
- `rag/`, `eval/`, `scripts/` da model yuklaydigan joy faqat `rag/models.py`, `rag/ingest.py`, `rag/rerank.py` (statik test); `huggingface_hub` va boshqa HTTP klientlar `tests/unit/test_network_paths.py` bilan taqiqlangan.

## Boshqa tashqi xizmatlar (audit natijasi, M4.5.1)

| Xizmat | Kod | Nima yuboriladi | Local-only rejimda holat |
|---|---|---|---|
| Qdrant | `rag/store.py`, `rag/target.py`, `rag/backup.py` | vektorlar, **parchalarning to'liq matni**, snapshotlar | **endpoint siyosati har doim**: shu kompyuter yoki ro'yxatdagi LAN serveri (HTTPS + API key), proxy yo'q ([pastda](#qdrant-siyosati-m4512)) |
| Hugging Face | Docling, `rag/ingest.py`, `rag/rerank.py` | model nomi va IP (matn emas) | **har doim oflayn** (M4.5.1.7); yuklash faqat `python -m rag models download` + `RAG_HF_ONLINE=1`. (M4.5.1 gacha tokenizator keshda bo'lsa ham ish paytida `huggingface.co` ga murojaat bo'lardi) |
| Docling | `rag/ingest.py` | — | masofaviy xizmatlar va tashqi plaginlar standart holda o'chiq; OCR mahalliy Tesseract |
| PostgreSQL | `rag/db.py` | hamma yozuvlar | `RAG_DATABASE_URL` / `RAG_DB_HOST` qayerni ko'rsatsa o'sha (standart `127.0.0.1`); manzil siyosati yo'q |
| Tashqi bazalar | `rag/connector/` | tasdiqlangan SQL | ataylab tashqi ([connector.md](connector.md)) |
| Brauzer | `static/` | — | tashqi resurs yo'q, CSP `default-src 'self'` |
| Qdrant telemetriyasi | `docker-compose.yml` | — | o'chirilgan, faqat `127.0.0.1` |

Skaner-PDF va DOCX indekslash oflayn local-only rejimda, tashqi ulanishlar bloklangan holda tekshirilgan: tashqariga **birorta ulanish urinishi bo'lmagan**.

## Qdrant siyosati (M4.5.1.2)

Qdrant'ga ketadigan so'rovlar **har bir hujjat parchasining to'liq matnini** olib yuradi. Shuning uchun bu siyosat **har doim** amal qiladi: yordamchi yoqiq bo'lsa ham, o'chiq bo'lsa ham. Uni o'chiradigan sozlama **yo'q**.

Kod: [rag/qdrant_endpoint.py](../rag/qdrant_endpoint.py) (siyosat va yagona transport), [rag/netpolicy.py](../rag/netpolicy.py) (Ollama siyosati bilan umumiy yordamchilar: xususiy manzil, ro'yxat, TLS konteksti, sir o'qish; Qdrant Ollama sozlamalariga bog'liq emas). Testlar: `tests/unit/test_qdrant_policy.py`, `tests/unit/test_qdrant_loopback_proxy.py`, `tests/integration/test_qdrant_tls_real.py`, `tests/integration/test_qdrant_proxy_real.py`.

| Server | Ruxsat | Shart |
|---|---|---|
| Shu kompyuter: `127.0.0.0/8`, `::1`, `localhost` | ha, standart | `http` yoki `https`; API key shart emas; proxy hech qachon |
| Tashkilot LAN serveri | faqat aniq `manzil:port` ro'yxatda bo'lsa | **faqat `https`**, tekshirilgan sertifikat va **API key**; proxy hech qachon |
| Ommaviy (Internet) manzil | **hech qachon** (ro'yxatga yozib ham bo'lmaydi) | — |
| Boshqa har qanday host nomi (`qdrant`, `*.cloud.qdrant.io`, `host.docker.internal`, ichki DNS nomi) | **hech qachon**, nom DNS orqali tekshirilmaydi | — |
| `0.0.0.0`, `::` | **rad** (bind manzili) | — |

Bulutga yoki boshqa manzilga **qaytish yo'q**: tekshiruv, TLS yoki autentifikatsiya xatosi so'rovni tugatadi.

### Sozlamalar

| O'zgaruvchi | Standart | Vazifasi |
|---|---|---|
| `RAG_QDRANT_URL` | `http://127.0.0.1:6333` | ilova ulanadigan manzil. Port yozilmasa 6333. Yo'l prefiksi mumkin (`https://10.0.5.30:6333/qdrant`) |
| `RAG_QDRANT_TRUSTED_ENDPOINTS` | bo'sh | LAN serverlari: aniq xususiy `manzil:port`, vergul bilan (`10.0.5.30:6333,[fd00::6]:6333`) |
| `RAG_QDRANT_API_KEY` | bo'sh | API key qiymati (secret manager muhitga qo'yadi) |
| `RAG_QDRANT_API_KEY_FILE` | bo'sh | API key fayli; ikkalasi birga berilsa xato |
| `RAG_QDRANT_CA_FILE` | bo'sh (tizim ombori) | tashkilotning xususiy CA sertifikati (PEM); berilsa **faqat shunga** ishoniladi |

**Sertifikat tekshiruvini o'chiradigan sozlama yo'q.** API key 16–4096 ta bo'sh joysiz ASCII belgi bo'lishi kerak. U **faqat tekshirilgan HTTPS** ustida `api-key` sarlavhasida yuboriladi; `http` loopback'ga **yuborilmaydi** (o'sha Qdrant key talab qilsa, `https` kerak). Key frontendga, modelga, logga yoki xato matniga tushmaydi ([pastda](#credential-redaction-m4513)). Fayl talablari va yaratish buyrug'i Ollama tokeni bilan bir xil ([yuqorida](#5-ilova-kompyuteri)):

```
python -c "from getpass import getpass; from rag import config; from rag.auth import secretfiles; secretfiles.write_secret('qdrant.key', getpass('API key: ')); print(config.SECRETS_DIR / 'qdrant.key')"
```

Key va CA fayli har so'rovda qayta o'qiladi: almashtirish uchun qayta ishga tushirish shart emas.

### LAN serverini sozlash

Qdrant HTTPS va API key'ni **o'zi** qo'llab-quvvatlaydi, reverse proxy shart emas. Sertifikatni [yuqoridagi buyruqlar](#4-sertifikat) bilan `IP:10.0.5.30` SAN bilan chiqaring. `docker-compose` namunasi (model serveridagi alohida o'rnatish; integratsiya testi aynan shu muhit o'zgaruvchilarini tekshiradi):

```yaml
services:
  qdrant:
    image: qdrant/qdrant:v1.20.0
    ports:
      - "10.0.5.30:6333:6333"          # faqat xususiy interfeys; gRPC (6334) ochilmaydi
    environment:
      QDRANT__SERVICE__ENABLE_TLS: "true"
      QDRANT__TLS__CERT: /tls/qdrant.crt
      QDRANT__TLS__KEY: /tls/qdrant.key
      QDRANT__SERVICE__API_KEY: ${QDRANT_API_KEY:?}
      QDRANT__TELEMETRY_DISABLED: "true"
    volumes:
      - ./tls:/tls:ro
      - qdrant_data:/qdrant/storage
volumes:
  qdrant_data:
```

Key: `python -c "import secrets; print(secrets.token_hex(32))"`. Firewall: 6333 faqat ilova kompyuteriga ochiq bo'lsin.

Ilova kompyuteri:

```
RAG_QDRANT_URL=https://10.0.5.30:6333
RAG_QDRANT_TRUSTED_ENDPOINTS=10.0.5.30:6333
RAG_QDRANT_CA_FILE=C:\org\org-ca.crt
RAG_QDRANT_API_KEY_FILE=C:\Users\<user>\AppData\Local\local-rag-assistant\secrets\qdrant.key
```

### Barcha yo'llar bitta joydan o'tadi

Har bir HTTP so'rovi `PolicyTransport` orqali ketadi. U **har so'rovda** sozlamalarni qaytadan tekshiradi, **tekshirilgan IP manzilga** ulanadi (sertifikat sozlangan manzil yoki `localhost` nomi uchun tekshiriladi), manzil o'zgargan so'rovni rad etadi, `api-key` ni faqat sozlamadan qo'yadi, **redirectni bajarmaydi** va **401/403 da darhol to'xtaydi**.

| Yo'l | Kim ishlatadi | Qanday o'tadi |
|---|---|---|
| `store.get_client` | indekslash, qidiruv, `/api/ask`, yordamchi, o'chirish, rollback, worker, `/readyz`, `/api/status` | `qdrant_endpoint.client` |
| `upload_points` (client ichida alohida HTTP client yaratadi) | indekslash | o'sha transport unga ham o'tadi |
| `Target.qdrant` | backup, restore, reconcile, snapshot yaratish/o'chirish | `qdrant_endpoint.client` |
| Versiya o'qish, snapshot yuklab olish va yuborish | backup, restore | `qdrant_endpoint.http_client` (avval `urllib` va `http.client` edi) |
| `qdrant-client` versiya tekshiruvi | client yaratilganda | **hamma manzil uchun o'chirilgan**: u transportdan o'tmaydigan alohida so'rov yuboradi |
| gRPC | — | ishlatilmaydi (`prefer_grpc` yo'q; test buni tekshiradi) |

`QdrantClient` faqat `rag/qdrant_endpoint.py` da yaratiladi (AST testi). `upload_points` darhol qayta urinmaydi (`max_retries=0`): aks holda rad etilgan serverga matn yana yuborilardi; muvaffaqiyatsiz ishni navbat qayta bajaradi.

Veb-server ruxsatsiz `RAG_QDRANT_URL` bilan **ishga tushmaydi** (hech narsaga ulanmasdan tekshiradi); worker va `backup`/`restore`/`reconcile` buyruqlari birinchi client yaratishda to'xtaydi (restore hech narsani o'zgartirmasdan).

### Nega LAN uchun ham proxy yo'q

Proxy orqali TCP ulanish **tekshirilgan IP'ga emas, proxy'ga** boradi, manzilni esa proxy hal qiladi: manzilni pinlash ma'nosini yo'qotadi, proxy (yoki unga ishonilgan korporativ CA) trafikni ko'rishi mumkin. Xususiy tarmoqdagi server uchun proxy kerak ham emas. Shuning uchun proxy hech qachon ishlatilmaydi va uni yoqadigan sozlama **yo'q**. `HTTP_PROXY`, `HTTPS_PROXY`, `ALL_PROXY` (katta/kichik), `NO_PROXY` va tizim proxy'si e'tiborga olinmaydi.

### Nega `0.0.0.0` va `::` rad etiladi

Bular **bind (unspecified) manzillar**: server "hamma interfeysda tingla" demoqchi bo'lganda ishlatiladi. O'lchov (2026-11-30): **Windows'da** mijoz `0.0.0.0` yoki `::` ga **umuman ulana olmaydi** (`WSAEADDRNOTAVAIL 10049`); **Linux'da** kernel ularni loopback deb talqin qiladi (`::` faqat `::1` ga yetadi). Ya'ni bu platformaga bog'liq, nostandart yozuv; M4.5.1.1 uni "shu kompyuter" deb hisoblardi. `RAG_QDRANT_URL` ni server o'qimaydi (u faqat ilovaning manzili), shuning uchun `OLLAMA_HOST` dan farqli ravishda uni "tarjima qilish" shart emas. `RAG_OLLAMA_URL` ham xuddi shunday rad etadi. **Eski konfiguratsiyaga ta'sir:** Windows'da bunday sozlama hech qachon ishlamagan; Linux'da ishlagan bo'lsa, endi aniq xato chiqadi — `127.0.0.1` yoki `[::1]` yozing. Qdrant **serverining** bind sozlamasi (`QDRANT__SERVICE__HOST`) ga bu tegmaydi.

### Eski konfiguratsiyalarga ta'sir (M4.5.1.2)

| Avval ishlagan | Endi | Yechim |
|---|---|---|
| `http://qdrant:6333` yoki boshqa nom (ilova konteynerda) | rad | `127.0.0.1` (bir mashina) yoki LAN: aniq IP + HTTPS + API key |
| Boshqa mashinadagi `http://` Qdrant | rad | yuqoridagi LAN sozlamasi |
| `0.0.0.0`, `::` | rad | `127.0.0.1` / `[::1]` |
| `127.1`, `2130706433` kabi qisqa yozuvlar | rad | to'liq manzil |
| URL ichida `user:parol@` | rad | `RAG_QDRANT_API_KEY` |
| Loopback `https`, CA faqat `SSL_CERT_FILE` bilan | sertifikat xatosi (M4.5.1.1 dan beri) | `RAG_QDRANT_CA_FILE` |

`docker-compose.yml` dagi standart Qdrant (`127.0.0.1:6333`, `http`) uchun **hech narsa o'zgarmaydi**. `qdrant-client` versiyasi yangilanmadi (1.20.0).

### Xatolar

| Sabab | Istisno | Audit sababi | `/readyz` |
|---|---|---|---|
| Manzil, sxema, ro'yxat, CA/key sozlamasi, boshqa manzilga so'rov | `QdrantNotAllowed` | `not_local` | `qdrant: unreachable` |
| Sertifikat yoki TLS | `QdrantTLSFailed` | `tls_failed` | `qdrant: unreachable` |
| 401 / 403 | `QdrantAuthFailed` | `auth_failed` | `qdrant: unreachable` |
| Redirect | `QdrantNotAllowed` | `redirect_rejected` | `qdrant: unreachable` |
| Javobda API key takrorlangan | `QdrantResponseRejected` | `response_rejected` | `qdrant: unreachable` |
| Ulanib bo'lmadi yoki server HTTP gapirmayapti | `httpx` xatosining o'z turi, matnsiz | `connection_failed` | `qdrant: unreachable` |
| Sekin javob (timeout) | `httpx` xatosining o'z turi, matnsiz | — (xavfsizlik rad etishi emas) | `qdrant: unreachable` |

`qdrant-client` ularni `ResponseHandlingException` ichiga o'raydi.

### Credential redaction (M4.5.1.3)

> **M4.5.1.2 hujjatidagi xato tuzatildi.** Unda "key faqat DEBUG logga, faqat javob sarlavhasi orqali tushishi mumkin, INFO darajasida bo'lmaydi" deb yozilgan edi. O'lchov (2026-11-30, key'ni qaytaruvchi server) buni **rad etdi**: standart **INFO** darajasida ham `httpx` reason phrase'ni yozardi, `h11` esa buzuq status, sarlavha yoki chunk'ni xato matniga **xom holda** qo'yardi va u `rag.health` WARNING logiga traceback bilan tushardi; `429 Retry-After` va noto'g'ri shakldagi `200` javobi ham shunday edi. DEBUG'da 11 ta sinov holatining hammasi sizib chiqardi. Endi hammasi yopilgan.

Himoya uch qatlamli. Log darajasi **o'zgartirilmaydi**:

1. **Transport chegarasi** (`rag/qdrant_endpoint.py`). Serverdan kelgan narsa ilovaga cheklangan holda o'tadi:
   - sarlavhalar: faqat `content-type` (yopiq ro'yxatdan), `content-encoding` (yopiq ro'yxatdan), `content-length` va `retry-after` (faqat raqam). **Reason phrase o'tkazilmaydi.** Shu bilan `Authorization`, `api-key`, `Set-Cookie`, `Location` va boshqa hamma sarlavha tashlanadi;
   - key yuborilgan so'rovning **xato javobi matni butunlay yashiriladi** (status va `Retry-After` qoladi). Key yuborilmagan (loopback `http`) javobning matni diagnostika uchun saqlanadi;
   - key yuborilgan muvaffaqiyatli javob (snapshot yuklab olishdan tashqari) o'qilib tekshiriladi: key istalgan harf kattaligida yoki JSON escape bilan takrorlansa, javob **ishlatilmaydi**;
   - ulanish va o'qish xatolari **turini saqlab, matnsiz va sabab zanjirisiz** (`__cause__`, `__context__` yo'q) qayta ko'tariladi;
   - chaqiruvchi qo'shgan `trace` callback olib tashlanadi (u xom sarlavhalarni ko'rardi).
2. **Transport kutubxonasining loglari** (`rag/logredaction.py`). `httpcore` ning har bir yozuvi **yaratilayotgan paytda** (record factory) faqat hodisa nomi va exception klassiga qisqartiriladi: `receive_response_headers.complete (details withheld: ...)`. Bu hamma `httpcore.*` loggerlariga (keyin qo'shiladiganiga ham) va har qanday handlerga amal qiladi. Maxfiy qiymatni qidirib filtrlanmaydi (boshqa yozilishi o'tib ketardi). Himoyaning o'zi xato bersa ham **asl matn yozilmaydi**. Har so'rovdan oldin himoya joyida ekani tekshiriladi; boshqa kutubxona factory'ni almashtirgan bo'lsa qayta o'rnatiladi; o'rnatib bo'lmasa **so'rov yuborilmaydi**.
3. `httpx` ning o'z logi (`HTTP Request: ...`) faqat ilova manzili va standart status matnini oladi, chunki reason phrase 1-qatlamda olib tashlanadi. Qdrant uchun `urllib` va `http.client` ishlatilmaydi (testlar tekshiradi).

**Oqibat:** DEBUG'da `httpcore` tafsilotlari **butun jarayon uchun** yashiriladi (masalan Hugging Face client'i uchun ham). Key bilan ishlaydigan LAN Qdrant'ning xato matni (masalan "vektor o'lchami mos emas") ilovada ko'rinmaydi: uni Qdrant serverining logidan qarang.

### Audit (M4.5.1.3)

Har bir rad etish xavfsizlik jurnaliga `qdrant_endpoint_refused` hodisasi bo'lib yoziladi. Yozuvda faqat vaqt, hodisa va yuqoridagi jadvaldagi **qat'iy sabab** bor; `principal_id` va `event_ref` bo'sh. URL, IP, port, API key, kolleksiya nomi, matn, so'rov, sertifikat yoki server javobi **yozilmaydi**; jurnal erkin matnni qabul qilmaydi (`ValueError`).

- **Hamma jarayonda, sozlamasiz:** veb-server, worker (`python -m rag.worker`), `backup`/`restore`/`reconcile` va eval skriptlari. Jurnal papkasi (`RAG_SECURITY_LOG_DIR`) birinchi rad etishda, faqat joriy foydalanuvchiga ochiq holda yaratiladi; rad etish bo'lmasa hech narsa yaratilmaydi.
- **Ulagich yoqilgan veb-serverda** ulagichning o'z jurnali ishlatiladi: yozish muvaffaqiyatsiz bo'lsa jurnal "unhealthy" bo'ladi va mavjud siyosatga ko'ra (D-14) ulagich tayyor emas deb hisoblanadi.
- **Spam yo'q:** bitta jarayonda bir xil sabab **daqiqada ko'pi bilan bir marta** yoziladi (har sabab alohida). Har jarayon o'z hisobini yuritadi: qayta-qayta ishga tushayotgan worker har safar bitta yozuv qo'shadi.
- **Yozib bo'lmasa:** rad etish **o'zgarmaydi** (so'rov allaqachon rad etilgan). Oddiy logda faqat sabab nomi bilan ogohlantirish daqiqada bir marta chiqadi; yozuv keyingi rad etishda qayta urinib ko'riladi va yozilmaguncha "yozilgan" deb hisoblanmaydi.

Testlar: `tests/unit/test_qdrant_redaction.py`, `tests/unit/test_qdrant_audit.py`, `tests/db/test_qdrant_audit_processes.py` (haqiqiy worker va veb-server jarayonlari).

## Yakuniy audit (M4.5.1.4)

### 1. M4.5.1.2 talablari: holat va dalil

Holatlar: **IMPLEMENTED_AND_TESTED** (kod bor, test o'tgan), **IMPLEMENTED_NOT_FULLY_TESTED**, **NOT_IMPLEMENTED**.

| Talab | Holat | Kod | Dalil |
|---|---|---|---|
| Loopback yoki aniq ro'yxatdagi xususiy `IP:port` | IMPLEMENTED_AND_TESTED | `qdrant_endpoint.check` | `test_qdrant_policy.py` (qabul qilinadigan va rad etiladigan manzillar) |
| Ommaviy IP va ruxsatsiz host nomlari rad | IMPLEMENTED_AND_TESTED | `check`, `netpolicy.parse_trusted` | ommaviy IP ro'yxatga yozib ham bo'lmaydi (testlangan); nomlar DNS'siz rad etiladi |
| Masofaviy uchun HTTPS | IMPLEMENTED_AND_TESTED | `check` | ro'yxatdagi manzilga `http` rad; Docker LAN sinovi |
| Xususiy CA | IMPLEMENTED_AND_TESTED | `QDRANT_CA_FILE`, `netpolicy.tls_context` | noto'g'ri, muddati o'tgan, manzil mos emas, almashtirilgan CA; Docker LAN |
| API key | IMPLEMENTED_AND_TESTED | `connection`, `PolicyTransport` | yo'q, noto'g'ri (aynan 1 so'rov), fayldan, almashtirish; haqiqiy Qdrant |
| IP pinning | IMPLEMENTED_AND_TESTED | `PolicyTransport._send`, SNI | `localhost` har so'rovda qayta tekshiriladi va manzil bilan ulanadi; "pinlanmagan" mutatsiyasi ushlangan |
| Redirect rad | IMPLEMENTED_AND_TESTED | `PolicyTransport._checked` | har yo'lda, boshqa joyga hech narsa bormaydi |
| Backup/restore/reconcile shu siyosatda | IMPLEMENTED_AND_TESTED | `backup.py`, `target.py` | AST testi; haqiqiy snapshot yuklash/yuborish TLS+key bilan |
| Ishga tushishda tekshiruv | IMPLEMENTED_AND_TESTED | `require_allowed`, birinchi client | veb-server, worker, `reconcile` va `backup` haqiqiy jarayonda (rad etilgan manzilda to'xtaydi va yozadi); `restore` tartibi (avval Qdrant, keyin PostgreSQL va fayllar) funksiya darajasida |
| Xavfsizlik audit hodisalari | IMPLEMENTED_AND_TESTED | `audit_to` (M4.5.1.3) | hamma jarayonda (haqiqiy worker va veb-server) |

### 2. 0.0.0.0 va :: — yakuniy qaror

Bular **bind (unspecified) manzillar**: "hamma interfeysda tingla". O'lchov: Windows'da mijoz ularga ulana olmaydi (`WSAEADDRNOTAVAIL 10049`), Linux'da `0.0.0.0` loopback'ga yetadi, `::` esa faqat `::1` ga. Qaror **manzilni kim o'qishiga** qarab:

| Qayerda yozilgan | Kim o'qiydi | Qaror | Sabab |
|---|---|---|---|
| `RAG_QDRANT_URL` | faqat ilova (client) | **rad** | bind manzili borib bo'ladigan joy emas; M4.5.1.1 dagi "shu kompyuter" talqini bekor qilingan |
| `RAG_OLLAMA_URL` | faqat ilova (client) | **rad** | xuddi shu |
| `OLLAMA_HOST` | **Ollama serveri** (bind) va, `RAG_OLLAMA_URL` bo'sh bo'lsa, ilova | **"shu kompyuter"** (`127.0.0.1` / `::1`) deb o'qiladi | o'zgaruvchi serverniki; Windows'da u odatda `0.0.0.0`, rad etilsa ilova ishlamay qolardi |

Eski konfiguratsiyaga ta'sir: `RAG_QDRANT_URL=http://0.0.0.0:6333` Windows'da hech qachon ishlamagan, Linux'da endi aniq xato bilan to'xtaydi. `OLLAMA_HOST=0.0.0.0` ta'sirlanmaydi. Dalil: `test_qdrant_policy.py::test_a_bind_address_is_not_a_destination`, `test_ollama_tls_auth.py` (bind manzili testlari), [ADR-P19](architecture-decisions.md).

### 3. Qolgan xavflar

| # | Xavf | Haqiqiy ssenariy | Ta'sir | Hozirgi himoya | Qoldiq | Keyingi chora |
|---|---|---|---|---|---|---|
| 1 | Kalit base64 yoki boshqa kodlashda qaytarilishi | key'ni biladigan (yoki uni takrorlaydigan nosoz) server 2xx javobda uni boshqa ko'rinishda yuboradi va noto'g'ri shakl `pydantic` xatosiga tushadi | kalit log o'qiy oladiganlarga ko'rinadi | sarlavhalar ro'yxati, reason yo'q, xato matni yashirin, oddiy/katta harf/URL-kodlangan/JSON-escape qaytarilgan javob rad | ixtiyoriy kodlash 2xx tanasida aniqlanmaydi | server ishonch chegarasi: shubha bo'lsa key'ni almashtiring; qo'shimcha kod kerak emas |
| 2 | Binar snapshotda maxfiy qiymat | hujjat matnida kalit bo'lsa, snapshot unda ham | backup fayli zaten **hamma hujjat matnini** saqlaydi | snapshot logga emas, faylga yoziladi | backup faylining o'zi maxfiy | backupni shifrlangan/yopiq joyda saqlash (alohida task) |
| 3 | Log rotation paytida parallel jarayonlar | veb-server, worker va CLI bir logga yozadi | **o'lchandi: 6 jarayon, 1800 yozuvdan 221 va 266 yo'qolgan** (12–15%), ko'pi jimgina | jarayonlararo fayl qulfi; endi 0 yo'qotish, 0 xato (Windows va Linux testi) | qulfni 10 s ichida ololmagan yozuv muvaffaqiyatsiz bo'ladi (log "unhealthy"); Windows'da fayl ochiq turgan o'quvchi aylantirishni to'sishi mumkin | yo'q |
| 4 | Token va kalit jarayon xotirasi/muhitida | shu foydalanuvchi huquqidagi boshqa jarayon `environ`ni yoki xotira dampini o'qiydi; worker butun muhitni meros qiladi | kalit/token o'g'irlanadi | `*_FILE` varianti (yopiq fayl, muhitga tushmaydi); hech qayerda loglanmaydi | fayldan o'qilgan qiymat ham xotirada turadi | alohida xizmat hisobi, secret manager, kalitlarni muntazam almashtirish |
| 5 | Worker va API audit farqi | API ulagich jurnalini, worker o'z nusxasini ishlatadi | farq faqat sog'liq holatida | bir xil fayl, bir xil format va qoidalar, bir xil rate limit | jarayon boshiga hisob: qayta-qayta ishga tushayotgan worker har safar bitta yozuv qo'shadi; faqat ulagich jurnalining yozuv xatosi "tayyor emas"ga olib keladi | yo'q |
| 6 | Windows va Linux'da bekor qilish | server jim qolgan (FIN'ga javob bermaydi), foydalanuvchi so'rovni bekor qiladi | model o'rni band qoladi | TLS: yordamchi oqim o'qiydi, darhol; `http` kutish: probe intervali ichida; oqim: idle timeout | Windows'da jim server bilan oqim paytida bekor qilish **idle timeout** (standart 30 s) gacha davom etadi. O'lchov (idle timeout 6 s, probe intervali 2 s, FIN'ga javob bermaydigan server): **Windows** oqim paytida 6.0 s, birinchi tokenni kutishda 1.0 s; **Linux** ikkalasida 0.0 s | LAN uchun TLS ishlatish (u ta'sirlanmaydi) |
| 7 | Exception zanjiri va traceback | server matni `from error` yoki `__context__` orqali `log.exception`ga tushadi | kalit/token log | Qdrant va Ollama transportida matnsiz va zanjirsiz; `reachable()` bilan testlangan | lokal o'zgaruvchilarni yig'adigan xato kuzatuv vositalari; `psycopg` kabi boshqa kutubxonalar | bunday vosita ulansa, lokal yig'ishni o'chirish |

### 4. Ochiq masalalar (M4.5 infratuzilmasini to'liq qabul qilishga to'sqinlik qiladiganlar va boshqalar)

1. ~~**Ollama siyosati faqat yordamchi yoqilganda amal qiladi, Qdrant siyosati esa har doim.**~~ **Yopildi (M4.5.1.5):** Ollama siyosati endi har doim amal qiladi, yordamchi o'chiq bo'lsa ham; worker hujjat matnini ruxsat etilmagan serverga yubora olmaydi. Buzuvchi o'zgarish va migratsiya: [pastda](#global-siyosat-yordamchi-holatidan-mustaqil-m4515).
2. ~~**Standart rejimda (yordamchi o'chiq) `huggingface.co` ga DNS so'rovi va HTTPS ulanish ketadi.**~~ **Yopildi (M4.5.1.7):** Hugging Face har doim oflayn, yuklash alohida buyruq bilan ([yuqorida](#oflayn-rejim-ornatish-va-ish-vaqti-alohida)). Buzuvchi o'zgarish: yangi o'rnatishda `python -m rag models download` bir marta bajarilishi shart (oldin birinchi PDF indekslashda model o'zi yuklanardi).
3. **`requirements-core.txt` dagi `ollama==0.6.3` hech qayerda ishlatilmaydi**; `tests/unit/test_network_paths.py` uni import qilishni taqiqlaydi. Paketni olib tashlash alohida qaror.
4. **GitHub CI bajarilmagan** (branch push qilinmagan). Jismoniy LAN serverida sinov o'tkazilmagan (faqat Docker'dagi xususiy IP).
5. `psycopg_pool` Python 3.14 da jarayon tugashida `PythonFinalizationError` ogohlantirishi chiqaradi (asos commit'da ham bor); exit kodiga ta'sir qilmagan.

## Global siyosat: yordamchi holatidan mustaqil (M4.5.1.5)

**Qoida:** Ollama orqali yuboriladigan hamma ma'lumot har doim shu siyosatdan o'tadi. Yordamchi yoqilgan yoki o'chiq — bu faqat funksiya holati.

### Nima o'zgardi

| | M4.5.1.4 gacha, yordamchi **o'chiq** | Endi (har doim) |
|---|---|---|
| `OLLAMA_HOST=http://10.0.0.7:11434` (boshqa kompyuter, `http`, tokensiz) | ishlardi: worker hujjat matnini unga yuborardi | **ishga tushmaydi**; xato matni nima qilishni aytadi |
| `OLLAMA_HOST=http://ollama.firma.uz:11434` (host nomi) | ishlardi | ishga tushmaydi (host nomlar hech qachon qabul qilinmaydi) |
| `OLLAMA_HOST=http://93.184.216.34:11434` (ommaviy manzil) | ishlardi | ishga tushmaydi |
| `RAG_OLLAMA_URL`, `RAG_OLLAMA_TOKEN(_FILE)`, `RAG_OLLAMA_CA_FILE`, `RAG_OLLAMA_TRUSTED_ENDPOINTS` | **o'qilmasdi** | har doim o'qiladi |
| `RAG_OLLAMA_URL=http://0.0.0.0:11434` | e'tiborsiz | xato (bind manzili manzil emas) |
| `OLLAMA_HOST=0.0.0.0` (Ollama **serveri** uchun bind) | ishlardi | ishlayveradi: klient uni "shu kompyuter" deb o'qiydi |
| Matn yuboriladigan so'rovdan oldin modelni tekshirish (`/api/show`, bulutga o'tkazilmaganmi) | yo'q | har bir so'rovdan oldin |
| Bulut model nomi (`...:cloud`, `...-cloud`) | rad etilmasdi | rad etiladi |
| Redirect | `urllib` bilan (`/readyz`) kuzatilishi mumkin edi | hech qachon bajarilmaydi |
| `HTTP_PROXY`/`HTTPS_PROXY` | `/readyz` tekshiruvi proksi orqali ketardi | hech qachon proksi ishlatilmaydi |
| Ollama o'chiq (oddiy uzilish) | jurnal yozilmasdi | `connection_failed` (daqiqada 1 yozuv) |

Qoida bir joyda ([rag/llm.py](../rag/llm.py), har bir ulanishdan oldin) va ishga tushishda ham ([`llm.require_allowed()`](../rag/llm.py): veb-server, worker). `rag/health.py` ham endi shu yo'ldan o'tadi (oldin `urllib` bilan alohida yo'l edi).

### Migratsiya

1. **Ollama shu kompyuterda (standart):** hech narsa qilmang. `OLLAMA_HOST=0.0.0.0` Ollama serveri uchun bind sifatida qolishi mumkin.
2. **Ollama boshqa kompyuterda (masalan yordamchi o'chiq bilan, `OLLAMA_HOST=http://10.0.0.7:11434`):** [B) LAN serveri](#b-tashkilotning-lan-serveri) bo'yicha sozlang: serverda HTTPS reverse proxy va token, ilovada `RAG_OLLAMA_URL=https://10.0.0.7:11443`, `RAG_OLLAMA_TRUSTED_ENDPOINTS=10.0.0.7:11443`, `RAG_OLLAMA_CA_FILE`, `RAG_OLLAMA_TOKEN_FILE`. `OLLAMA_HOST` ni ilova muhitidan olib tashlang. `RAG_ASSISTANT_ENABLED` ga tegmang.
3. **Ommaviy yoki bulut Ollama:** qo'llab-quvvatlanmaydi.
4. **Tekshirish (hech narsaga ulanmaydi):** ilova muhitida `python -c "from rag import llm; llm.require_allowed()"`. Jim tugasa sozlama to'g'ri; aks holda sozlama nomi va sabab bilan xato.

Eski sozlama bilan ishga tushirilsa veb-server va worker **darrov** to'xtaydi, xatoda `OLLAMA_HOST is not allowed` (yoki `RAG_OLLAMA_URL is not allowed`) va nima qilish kerakligi yoziladi; jim ulanish ham, zaxira yo'l ham yo'q. Sabab xavfsizlik jurnaliga (`model_endpoint_refused`, `not_local`) yoziladi.

### Isbot

Eng muhim test: yordamchi **o'chiq** bo'lsa ham worker hujjat matnini ruxsat etilmagan Ollama'ga yubora olmaydi. Buni almashtirilgan funksiya emas, **tarmoq kuzatuvi** ko'rsatadi: kompyuterning xususiy, ro'yxatda yo'q manzilida tinglovchi turadi (eski o'rnatishdagi Ollama o'rnida); u avval bitta nazorat ulanishini sanaydi, keyin worker (haqiqiy jarayon va haqiqiy baza bilan) ishlaydi: **0 ulanish, 0 bayt**. Hamma holatlar (loopback, ro'yxatdagi LAN, ommaviy IP, ro'yxatda yo'q xususiy IP, host nomi, redirect, bulut model, proksi, worker embedding, `/readyz`, `/api/ask`, isitish) yordamchi yoqilgan **va** o'chiq holda sinaladi: `tests/unit/test_ollama_policy_global.py`, `tests/db/test_ollama_policy_worker.py`, `tests/db/test_ollama_audit_processes.py`.

## Nimani qamramaydi (xavfsizlik cheklovlari)

- **Hugging Face:** `RAG_HF_ONLINE=1` bilan `models download` ishlayotganda shu jarayon `huggingface.co` ga ulanadi (model nomi, kutubxona versiyalari va tashqi IP ketadi, hujjat matni emas). Ilova yuklangan model fayllarini o'zi tekshirmaydi (imzo yoki xesh yo'q): kesh papkasiga yozish huquqi bor jarayon modelni almashtira oladi.
- **Qdrant:** sertifikat bekor qilinishi tekshirilmaydi, mTLS yo'q. Ro'yxatdagi server yoki loopback ortidagi tunnel buzilgan bo'lsa, ilova matn qayerga ketishini bilmaydi. Qdrant'dagi ma'lumot diskda shifrlanmaydi; API key bitta (o'qish va yozish uchun umumiy). `PostgreSQL` uchun manzil siyosati yo'q.
- **Credential redaction chegarasi:** key'ni **ataylab niqoblab** qaytaradigan server (masalan base64 yoki teskari yozib) tekshiruvdan o'tadi; bunday server key'ni allaqachon biladi. Snapshot fayli (binar) tekshirilmaydi: u logga yozilmaydi, faylga tushadi. Hujjat matnining o'zida API key bo'lsa, uni qaytargan javob rad etiladi (`response_rejected`). Lokal o'zgaruvchilarni ham yig'adigan xato kuzatuv vositalari (masalan Sentry uslubidagi) bu himoyaga kirmaydi.
- **Token va kalit jarayon muhitida:** ular `RAG_OLLAMA_TOKEN` / `RAG_QDRANT_API_KEY` muhit o'zgaruvchisida tursa, shu foydalanuvchi huquqidagi jarayon va jarayonning bola jarayonlari (worker) ularni o'qiy oladi; fayl varianti (`*_FILE`) muhitga tushmaydi. Qarang: [yakuniy audit](#yakuniy-audit-m4514).
- **Loopback ortidagi proksi:** `127.0.0.1` da turgan port-forward, SSH tunnel yoki proksi masofaga uzatsa, ilova buni aniqlay olmaydi.
- **LAN serveriga ishonch:** ilova serverning haqiqatan nima qilishini tekshira olmaydi (`/api/show` serverning rost javobiga tayanadi). Server yoki proxy buzilsa, matn istalgan joyga ketishi mumkin. Ro'yxatga qo'shish — o'sha serverga to'liq ishonch.
- **Sertifikat bekor qilinishi** (CRL/OCSP) tekshirilmaydi: bekor qilingan, lekin muddati o'tmagan sertifikat qabul qilinadi. Qisqa muddatli sertifikat va CA almashtirish ishlating. Certificate pinning yo'q: ishonilgan CA chiqargan, shu IP uchun har qanday sertifikat qabul qilinadi.
- **Client sertifikati (mTLS)** qo'llab-quvvatlanmaydi.
- **Token xotirada** va (muhit o'zgaruvchisi bo'lsa) jarayon muhitida turadi: shu foydalanuvchi huquqidagi jarayon uni o'qiy oladi.
- **Windows'da bekor qilish:** javob oqimi boshlangandan keyin lokal ulanishni yopish kutayotgan o'quvchini darhol uyg'otmaydi; to'xtash server ulanishni yopishiga (Ollama va nginx buni qiladi), aks holda `RAG_LLM_IDLE_TIMEOUT_S` ga tayanadi. Birinchi javobni kutish paytida `https` da bekor qilish serverdan mustaqil, darhol; `http` da ko'pi bilan `RAG_OLLAMA_PROBE_INTERVAL_S` ichida.
- **Tashqi ma'lumotlar bazalari:** ulagich ularga ataylab ulanadi ([connector.md](connector.md)).
