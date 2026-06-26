import argparse
import html
import os
import posixpath
import re
import shutil
import sys
import xml.etree.ElementTree as ET
from decimal import Decimal, InvalidOperation
from pathlib import Path
from urllib.parse import quote_plus
from urllib.request import Request, urlopen

FEED_URL = os.getenv("QUICK_DEAL_FEED_URL", "https://example.com/feed.xml")
BASE_DIR = Path(__file__).resolve().parent
GENERATED_DIR = BASE_DIR / "generated"
TEMPLATE_PATH = BASE_DIR / "presentation.html"
LOGO_PATH = BASE_DIR / "nav-logo.png"
REMOTE_GENERATED_ROOT = os.getenv("PRESENTATIONS_REMOTE_ROOT", "/var/www/presentations/generated")

PARAGRAPH_RE = re.compile(r"<p\b[^>]*>(.*?)</p>", re.I | re.S)
BREAK_RE = re.compile(r"<br\s*/?>", re.I)
TAG_RE = re.compile(r"<[^>]+>")


def read_access(path: str | None = None) -> tuple[str, str, str]:
    ip = os.getenv("PRESENTATIONS_SSH_HOST", "").strip()
    user = os.getenv("PRESENTATIONS_SSH_USER", "").strip()
    password = os.getenv("PRESENTATIONS_SSH_PASSWORD", "").strip()

    if ip and user and password:
        return ip, user, password

    if path:
        access_path = BASE_DIR / path
        if access_path.exists():
            text = access_path.read_text(encoding="utf-8")
            ip_match = re.search(r"IP[^:]*:\s*([0-9.]+)", text)
            user_match = re.search(r"Имя пользователя:\s*(\S+)", text, re.I)
            password_match = re.search(r"Пароль:\s*(\S+)", text, re.I)
            if ip_match and user_match and password_match:
                return ip_match.group(1), user_match.group(1), password_match.group(1)

    raise RuntimeError(
        "Set PRESENTATIONS_SSH_HOST, PRESENTATIONS_SSH_USER and PRESENTATIONS_SSH_PASSWORD "
        "or provide a local access file outside the repository."
    )


def fetch_feed(feed_url: str) -> bytes:
    request = Request(
        feed_url,
        headers={
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
            "Accept": "application/xml,text/xml;q=0.9,*/*;q=0.8",
        },
    )
    with urlopen(request, timeout=60) as response:
        return response.read()


def load_feed(feed_url: str, feed_file: str | None) -> bytes:
    if feed_file:
        return Path(feed_file).read_bytes()
    return fetch_feed(feed_url)


def text_of(node: ET.Element, tag: str) -> str:
    child = node.find(tag)
    if child is None or child.text is None:
        return ""
    return child.text.strip()


def child_texts(node: ET.Element, tag: str, child_tag: str = "option") -> list[str]:
    parent = node.find(tag)
    if parent is None:
        return []
    values: list[str] = []
    for child in parent.findall(child_tag):
        if child.text and child.text.strip():
            values.append(child.text.strip())
    return values


def image_urls(node: ET.Element) -> list[str]:
    images = node.find("Images")
    if images is None:
        return []
    values: list[str] = []
    for image in images.findall("Image"):
        url = (image.get("url") or "").strip()
        if url:
            values.append(url)
    return values


def parse_decimal(value: str) -> Decimal | None:
    if not value:
        return None
    normalized = value.replace(" ", "").replace(",", ".")
    try:
        return Decimal(normalized)
    except InvalidOperation:
        return None


def format_decimal(value: str, suffix: str = "") -> str:
    decimal_value = parse_decimal(value)
    if decimal_value is None:
        return value
    text = format(decimal_value, "f").rstrip("0").rstrip(".")
    text = text.replace(".", ",")
    if suffix:
        return f"{text} {suffix}"
    return text


def format_money(value: str) -> str:
    decimal_value = parse_decimal(value)
    if decimal_value is None:
        return value
    rubles = int(decimal_value.quantize(Decimal("1")))
    return f"{rubles:,}".replace(",", " ") + " ₽"


def format_area(value: str) -> str:
    if not value:
        return ""
    return f"{format_decimal(value)} м²"


def normalize_price_type(value: str) -> str:
    if not value:
        return ""
    return value.replace("м2", "м²")


def html_to_text(fragment: str) -> str:
    text = BREAK_RE.sub("\n", fragment)
    text = TAG_RE.sub("", text)
    text = html.unescape(text)
    text = text.replace("\xa0", " ")
    return text.strip()


def description_paragraphs(description_html: str) -> list[str]:
    matches = PARAGRAPH_RE.findall(description_html)
    chunks = matches if matches else [description_html]
    paragraphs: list[str] = []
    for chunk in chunks:
        text = html_to_text(chunk)
        for line in text.splitlines():
            clean = line.strip()
            if clean:
                paragraphs.append(clean)
    return paragraphs


def normalize_description_html(description_html: str) -> str:
    clean = description_html.strip()
    if not clean:
        return "<p>Описание объекта скоро появится.</p>"
    if "<p" not in clean.lower():
        lines = [html.escape(line) for line in description_paragraphs(clean)]
        return "\n".join(f"<p>{line}</p>" for line in lines) or "<p>Описание объекта скоро появится.</p>"
    return clean


def append_unique(values: list[str], candidate: str, limit: int | None = None) -> None:
    clean = candidate.strip()
    if not clean:
        return
    if clean in values:
        return
    if limit is not None and len(values) >= limit:
        return
    values.append(clean)


def extract_benefits(description_html: str, ad: ET.Element) -> list[str]:
    paragraphs = description_paragraphs(description_html)
    benefits: list[str] = []
    bullet_prefixes = ("·", "•", "-", "–", "—", "")

    for paragraph in paragraphs:
        if paragraph.startswith(bullet_prefixes):
            append_unique(benefits, paragraph.lstrip("".join(bullet_prefixes)).strip(), limit=5)

    if len(benefits) < 5:
        for paragraph in paragraphs:
            clean = paragraph.strip()
            if not clean or clean.endswith(":"):
                continue
            if clean.startswith("#"):
                continue
            if any(marker in clean.lower() for marker in ("комисси", "предлагается к продаже")):
                continue
            append_unique(benefits, clean, limit=5)

    entrance_bits = [text_of(ad, "Entrance"), text_of(ad, "EntranceAdditionally")]
    parking_bits = [text_of(ad, "ParkingType"), *child_texts(ad, "ParkingAdditionally")]
    field_fallbacks = [
        ", ".join(part for part in entrance_bits if part),
        ", ".join(part for part in parking_bits if part),
        text_of(ad, "Heating"),
        text_of(ad, "ObjectType"),
        text_of(ad, "BuildingType"),
    ]
    for fallback in field_fallbacks:
        append_unique(benefits, fallback, limit=5)

    return benefits[:5]


def icon_labels(ad: ET.Element) -> list[str]:
    labels: list[str] = []
    entrance_extra = text_of(ad, "EntranceAdditionally")
    entrance = text_of(ad, "Entrance")
    parking = text_of(ad, "ParkingType")
    heating = text_of(ad, "Heating")
    power = text_of(ad, "PowerGridCapacity")
    object_type = text_of(ad, "ObjectType")
    place_is_rented = text_of(ad, "PlaceIsRented")

    if entrance_extra:
        append_unique(labels, entrance_extra, limit=4)
    elif entrance:
        append_unique(labels, entrance, limit=4)

    if parking:
        append_unique(labels, parking, limit=4)

    if heating:
        append_unique(labels, f"{heating} отопление", limit=4)

    if power:
        append_unique(labels, f"{format_decimal(power)} кВт", limit=4)

    if place_is_rented.lower() == "да":
        append_unique(labels, "Арендный поток", limit=4)

    if object_type:
        append_unique(labels, object_type, limit=4)

    return labels[:4]


def join_values(*values: str) -> str:
    return ", ".join(value for value in values if value)


def format_h1(title: str) -> str:
    words = title.split()
    if len(words) < 4:
        return html.escape(title)
    split_index = max(2, len(words) // 2)
    first_line = " ".join(words[:split_index])
    second_line = " ".join(words[split_index:])
    return f"{html.escape(first_line)}<br>\n{html.escape(second_line)}"


def replace_title(head: str, title: str) -> str:
    return re.sub(r"<title>.*?</title>", f"<title>{html.escape(title)}</title>", head, count=1, flags=re.S)


def public_id_from_xml_id(ad_id: str) -> str:
    match = re.search(r"(\d+)$", ad_id)
    if match:
        return match.group(1)
    digits = "".join(re.findall(r"\d+", ad_id))
    return digits or ad_id


def display_title(ad: ET.Element) -> str:
    raw_title = text_of(ad, "Title")
    xml_id = text_of(ad, "Id")
    operation = text_of(ad, "OperationType")
    object_type = text_of(ad, "ObjectType")
    category = text_of(ad, "Category")

    if raw_title and raw_title != xml_id:
        return raw_title
    if operation and object_type:
        return f"{operation} {object_type}"
    if operation and category:
        return f"{operation} объект недвижимости"
    if object_type:
        return object_type
    if category:
        return category
    return "Объект недвижимости"


def display_operation(ad: ET.Element) -> str:
    transaction = text_of(ad, "TransactionType")
    operation = text_of(ad, "OperationType")

    if transaction:
        return transaction
    if operation:
        lowered = operation.lower()
        if "сдам" in lowered or "аренд" in lowered:
            return "Аренда"
        if "продам" in lowered or "продаж" in lowered:
            return "Продажа"
        return operation
    return "Не указана"


def choose_secondary_metric(price: str, square: str, price_type: str) -> tuple[str, str]:
    price_value = parse_decimal(price)
    square_value = parse_decimal(square)
    normalized_price_type = normalize_price_type(price_type)

    if normalized_price_type:
        if "м²" in normalized_price_type:
            return "Площадь", format_area(square)
        return "Тип цены", normalized_price_type

    if price_value is None or square_value is None or square_value == 0:
        return "Площадь", format_area(square)

    per_meter = (price_value / square_value).quantize(Decimal("1"))
    return "Цена за м²", format_money(str(per_meter))


def choose_main_price(price: str, price_type: str) -> str:
    value = format_money(price)
    normalized_price_type = normalize_price_type(price_type)
    if not normalized_price_type:
        return value
    if "м²" in normalized_price_type:
        return f"{value} / м²"
    return f"{value} / {normalized_price_type}"


def build_specs(ad: ET.Element) -> list[tuple[str, str]]:
    parking = join_values(text_of(ad, "ParkingType"), *child_texts(ad, "ParkingAdditionally"))
    entrance = join_values(text_of(ad, "Entrance"), text_of(ad, "EntranceAdditionally"))
    specs = [
        ("Тип объекта", text_of(ad, "ObjectType")),
        ("Категория", text_of(ad, "Category")),
        ("Операция", text_of(ad, "OperationType")),
        ("Площадь", format_area(text_of(ad, "Square"))),
        ("Этаж", text_of(ad, "Floor")),
        ("Отделка", text_of(ad, "Decoration")),
        ("Высота потолков", f"{format_decimal(text_of(ad, 'CeilingHeight'))} м" if text_of(ad, "CeilingHeight") else ""),
        ("Парковка", parking),
        ("Тип здания", text_of(ad, "BuildingType")),
        ("Вход", entrance),
        ("Отопление", text_of(ad, "Heating")),
        ("Право", text_of(ad, "PropertyRights")),
        ("Сделка", text_of(ad, "TransactionType")),
        ("Тип цены", normalize_price_type(text_of(ad, "PriceType"))),
        ("Класс здания", text_of(ad, "BuildingClass")),
        ("Мощность", f"{format_decimal(text_of(ad, 'PowerGridCapacity'))} кВт" if text_of(ad, "PowerGridCapacity") else ""),
        ("Бизнес", text_of(ad, "BusinessType")),
        ("Подтип бизнеса", text_of(ad, "BusinessSubType")),
        ("Арендовано", text_of(ad, "PlaceIsRented")),
    ]
    return [(label, value) for label, value in specs if value]


def parse_feed_ad(feed_bytes: bytes, ad_id: str | None) -> ET.Element:
    root = ET.fromstring(feed_bytes)
    ads = root.findall("Ad")
    if not ads:
        raise ValueError("В XML-фиде не найдено ни одного объявления.")
    if not ad_id:
        return ads[0]
    for ad in ads:
        xml_id = text_of(ad, "Id")
        if xml_id == ad_id or public_id_from_xml_id(xml_id) == ad_id:
            return ad
    raise ValueError(f"Объявление с Id '{ad_id}' не найдено в XML-фиде.")


def build_html(ad: ET.Element) -> str:
    title = display_title(ad)
    template = TEMPLATE_PATH.read_text(encoding="utf-8")
    head = replace_title(
        template.split("<body>", 1)[0],
        f"Новактив — {title}",
    )
    script = template.split("<script>", 1)[1].split("</script>", 1)[0]

    ad_id = text_of(ad, "Id")
    category = text_of(ad, "Category")
    price = text_of(ad, "Price")
    square = text_of(ad, "Square")
    floor = text_of(ad, "Floor")
    ceiling_height = text_of(ad, "CeilingHeight")
    description_html = normalize_description_html(text_of(ad, "Description"))
    benefits = extract_benefits(description_html, ad)
    icons = icon_labels(ad)
    specs = build_specs(ad)
    images = image_urls(ad)
    manager = text_of(ad, "ManagerName")
    email = text_of(ad, "Email")
    phone = text_of(ad, "ContactPhone")
    address = text_of(ad, "Address")
    latitude = text_of(ad, "Latitude")
    longitude = text_of(ad, "Longitude")
    price_type = text_of(ad, "PriceType")
    secondary_label, secondary_value = choose_secondary_metric(price, square, price_type)
    avatar_name = quote_plus(manager)
    main_image = images[0] if images else ""
    location_extra = display_operation(ad)
    ceiling_text = f"{format_decimal(ceiling_height)} м" if ceiling_height else "Не указано"
    description_block = description_html

    body = f"""<body>

<div class="page">

<header class="reveal">
  <a class="logo logo-link" href="https://novactiv.ru/" target="_blank" rel="noopener noreferrer" aria-label="Novactiv">
    <img class="logo-image" src="nav-logo.png" alt="Novactiv">
  </a>

  <div class="top">
    <button class="top-action pdf-trigger" id="pdfTrigger" type="button">Скачать PDF</button>
    <div class="share-shell">
      <button class="top-action share-trigger" id="shareToggle" type="button" aria-expanded="false" aria-controls="shareMenu">
        Поделиться
      </button>
      <div class="share-menu" id="shareMenu" aria-hidden="true">
        <div class="share-grid">
          <a class="share-card" id="shareWhatsapp" href="#" target="_blank" rel="noopener noreferrer" aria-label="Отправить в WhatsApp">
            <span class="share-icon">WA</span>
            <span class="share-label">WhatsApp</span>
          </a>
          <a class="share-card" id="shareTelegram" href="#" target="_blank" rel="noopener noreferrer" aria-label="Отправить в Telegram">
            <span class="share-icon">TG</span>
            <span class="share-label">Telegram</span>
          </a>
          <a class="share-card" id="shareEmail" href="#" aria-label="Отправить по почте">
            <span class="share-icon">@</span>
            <span class="share-label">Почта</span>
          </a>
          <a class="share-card" id="shareVk" href="#" target="_blank" rel="noopener noreferrer" aria-label="Отправить во ВКонтакте">
            <span class="share-icon">VK</span>
            <span class="share-label">VK</span>
          </a>
          <button class="share-card" id="shareCopy" type="button" aria-label="Скопировать ссылку">
            <span class="share-icon">URL</span>
            <span class="share-label">Ссылка</span>
          </button>
        </div>
        <div class="share-feedback" id="shareFeedback">Отправить презентацию</div>
      </div>
    </div>
  </div>
</header>

<section class="hero">

<aside class="reveal">

<div class="location">
{html.escape(address)}
</div>

<h1>
{format_h1(title)}
</h1>

<div class="tag">
{html.escape(category)}
</div>

<div class="price">
{html.escape(choose_main_price(price, price_type))}
</div>

<div class="small">
{html.escape(secondary_label)}
</div>

<div class="sqm">
{html.escape(secondary_value)}
</div>

<div class="facts">

<div class="fact">
<span>Площадь</span>
<b>{html.escape(format_area(square))}</b>
</div>

<div class="fact">
<span>Этаж</span>
<b>{html.escape(floor or "Не указан")}</b>
</div>

<div class="fact">
<span>Потолки</span>
<b>{html.escape(ceiling_text)}</b>
</div>

</div>

<h3>Преимущества объекта</h3>

<ul>
{''.join(f'<li>{html.escape(item)}</li>' for item in benefits)}
</ul>

</aside>

<div class="main-photo reveal">

<img id="mainImage"
src="{html.escape(main_image)}">

<div class="arrow left" id="prevBtn">‹</div>
<div class="arrow right" id="nextBtn">›</div>

<div class="dots" id="dots"></div>

</div>

<aside class="reveal">

<div class="card agent">

<img class="avatar"
src="https://ui-avatars.com/api/?name={avatar_name}&background=bd8b2e&color=fff&size=300">

<h2>{html.escape(manager)}</h2>

<p>Эксперт по недвижимости</p>

<div class="contact">
☎ {html.escape(phone)}
</div>

<div class="contact">
✉ {html.escape(email)}
</div>

</div>

<div class="card">

<h3>Связаться с агентом</h3>

<input placeholder="Ваше имя">
<input placeholder="Ваш телефон">

<textarea placeholder="Сообщение"></textarea>

<button>Отправить</button>

</div>

</aside>

</section>

<section class="gallery reveal" id="gallery">

{''.join('<img src="' + html.escape(url) + '">' + chr(10) for url in images)}
</section>

<section class="info reveal">

<div class="specs">

<h3>Подробные характеристики</h3>

{''.join('<div class="row"><span>' + html.escape(label) + '</span><span>' + html.escape(value) + '</span></div>' + chr(10) for label, value in specs)}
</div>

<div class="desc">

<h3>Описание объекта</h3>

{description_block}

<div class="icons">

{''.join('<div>' + html.escape(label) + '</div>' + chr(10) for label in icons)}

</div>

</div>

</section>

<section class="location-block reveal">

<div>

<h3>Расположение</h3>

<p>
{html.escape(address)}
</p>

<p>Координаты: {html.escape(latitude or "не указаны")}, {html.escape(longitude or "не указаны")}</p>
<p>Операция: {html.escape(location_extra)}</p>

</div>

<div class="map">

<iframe
src="https://yandex.ru/map-widget/v1/?ll={html.escape(longitude)}%2C{html.escape(latitude)}&z=15&pt={html.escape(longitude)},{html.escape(latitude)},pm2rdm"
allowfullscreen="true">
</iframe>

</div>

</section>

<footer class="reveal">

<div>
<a class="logo logo-link" href="https://novactiv.ru/" target="_blank" rel="noopener noreferrer" aria-label="Novactiv">
  <img class="logo-image" src="nav-logo.png" alt="Novactiv">
</a>

<div class="copy">
© 2026 Novactiv. Все права защищены.
</div>
</div>

<button class="outline">
Связаться с нами
</button>

</footer>

</div>

<div class="lightbox" id="lightbox" aria-hidden="true">
  <button class="lightbox-close" id="lightboxClose" type="button" aria-label="Закрыть">×</button>
  <button class="lightbox-nav lightbox-prev" id="lightboxPrev" type="button" aria-label="Предыдущее фото">‹</button>
  <img id="lightboxImage" alt="Фото объекта">
  <button class="lightbox-nav lightbox-next" id="lightboxNext" type="button" aria-label="Следующее фото">›</button>
</div>

<script>{script}</script>

</body>
</html>
"""

    return head + body


def ensure_remote_dir(sftp, remote_dir: str) -> None:
    current = "/"
    for part in [segment for segment in remote_dir.split("/") if segment]:
        current = posixpath.join(current, part)
        try:
            sftp.stat(current)
        except FileNotFoundError:
            sftp.mkdir(current)


def publish_directory(local_dir: Path, remote_root: str) -> tuple[str, str]:
    sys.path.insert(0, str(BASE_DIR / ".ssh_deps_manual"))
    import paramiko

    ip, user, password = read_access()
    remote_dir = posixpath.join(remote_root.rstrip("/"), local_dir.name)
    client = paramiko.SSHClient()
    client.set_missing_host_key_policy(paramiko.AutoAddPolicy())
    client.connect(
        ip,
        username=user,
        password=password,
        timeout=15,
        auth_timeout=15,
        look_for_keys=False,
        allow_agent=False,
    )
    try:
        sftp = client.open_sftp()
        try:
            ensure_remote_dir(sftp, remote_dir)
            for local_file in local_dir.iterdir():
                if local_file.is_file():
                    sftp.put(str(local_file), posixpath.join(remote_dir, local_file.name))
        finally:
            sftp.close()
    finally:
        client.close()

    base_url = f"http://{ip}/presentations/generated/{local_dir.name}"
    return remote_dir, base_url


def write_output(html_content: str, public_id: str, output_root: Path | None = None) -> Path:
    root = output_root or GENERATED_DIR
    output_dir = root / public_id
    output_dir.mkdir(parents=True, exist_ok=True)
    presentation_path = output_dir / "presentation.html"
    presentation_path.write_text(html_content, encoding="utf-8")
    shutil.copyfile(presentation_path, output_dir / "index.html")
    shutil.copyfile(LOGO_PATH, output_dir / LOGO_PATH.name)
    return output_dir


def generate_presentation(
    ad_id: str | None = None,
    feed_url: str = FEED_URL,
    feed_file: str | None = None,
    output_root: Path | None = None,
) -> dict[str, str]:
    feed_bytes = load_feed(feed_url, feed_file)
    ad = parse_feed_ad(feed_bytes, ad_id)
    xml_id = text_of(ad, "Id")
    public_id = public_id_from_xml_id(xml_id)
    html_content = build_html(ad)
    output_dir = write_output(html_content, public_id, output_root=output_root)
    return {
        "generated": str(output_dir),
        "id": xml_id,
        "public_id": public_id,
        "title": text_of(ad, "Title") or text_of(ad, "ObjectType"),
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Собирает презентацию Novactiv из XML-фида Quick Deal.")
    parser.add_argument("--id", help="XML Id объявления. Если не указан, берётся первое объявление из фида.")
    parser.add_argument("--feed-url", default=FEED_URL, help="Ссылка на XML-фид.")
    parser.add_argument("--feed-file", help="Локальный XML-файл вместо загрузки по сети.")
    parser.add_argument("--publish", action="store_true", help="После генерации загрузить папку на сервер.")
    parser.add_argument(
        "--remote-root",
        default=REMOTE_GENERATED_ROOT,
        help="Корневая папка generated на сервере для публикации.",
    )
    args = parser.parse_args()

    if not TEMPLATE_PATH.exists():
        raise FileNotFoundError(f"Не найден шаблон: {TEMPLATE_PATH}")
    if not LOGO_PATH.exists():
        raise FileNotFoundError(f"Не найден логотип: {LOGO_PATH}")

    result = generate_presentation(
        ad_id=args.id,
        feed_url=args.feed_url,
        feed_file=args.feed_file,
        output_root=GENERATED_DIR,
    )

    output_dir = Path(result["generated"])
    print(f"generated={output_dir}")
    print(f"id={result['id']}")
    print(f"public_id={result['public_id']}")
    print(f"title={result['title']}")

    if args.publish:
        remote_dir, base_url = publish_directory(output_dir, args.remote_root)
        print(f"published={remote_dir}")
        print(f"url={base_url}/")
        print(f"presentation_url={base_url}/presentation.html")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
