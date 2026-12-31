"""Generate data/products.xlsx: electronics catalog (prices in PKR).

Mobile Phones and Laptops have 35 and 34 items; the other three categories have 20 each.

Prices are realistic samples, not live market prices: check them before taking real orders.
Several items per category have zero stock so out-of-stock answers can be tested.

Usage:  python scripts/make_sample_products.py [--force]
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

import pandas as pd

ROOT = Path(__file__).resolve().parent.parent
OUT = ROOT / "data" / "products.xlsx"

PHONES, LAPTOPS, CHARGERS, AUDIO, ACCESSORIES = (
    "Mobile Phones",
    "Laptops",
    "Chargers & Power Banks",
    "Audio",
    "Accessories",
)

# (name, category, price, qty, description, aliases)
PRODUCTS: list[tuple[str, str, int, int, str, str]] = [
    # ---------------------------------------------------------------- Mobile Phones
    ("Samsung Galaxy A15 128GB", PHONES, 54999, 40, "6.5 inch display, 50MP camera, 5000mAh battery, 6GB RAM.", "mobile, galaxy"),
    ("Samsung Galaxy A35 256GB", PHONES, 104999, 12, "6.6 inch AMOLED display, 50MP camera, 8GB RAM, water resistant.", "mobile, galaxy"),
    ("Samsung Galaxy S24 256GB", PHONES, 284999, 5, "Flagship, 6.2 inch AMOLED display, Galaxy AI features, 8GB RAM.", "mobile, galaxy, flagship"),
    ("Samsung Galaxy S24 Ultra 512GB", PHONES, 429999, 0, "Top flagship with built-in S Pen, 200MP camera, 12GB RAM.", "mobile, galaxy, flagship"),
    ("iPhone 15 128GB", PHONES, 329999, 6, "6.1 inch display, 48MP camera, USB C charging, Dynamic Island.", "apple, mobile"),
    ("iPhone 15 Pro 256GB", PHONES, 449999, 3, "Titanium body, A17 Pro chip, triple camera with 3x zoom.", "apple, mobile"),
    ("iPhone 16 128GB", PHONES, 379999, 0, "A18 chip, camera control button, Apple Intelligence ready.", "apple, mobile"),
    ("iPhone 13 128GB", PHONES, 199999, 8, "6.1 inch display, A15 chip, dual camera. Good value iPhone.", "apple, mobile"),
    ("Xiaomi Redmi Note 13 256GB", PHONES, 64999, 30, "6.67 inch AMOLED display, 108MP camera, 33W fast charging.", "mobile, redmi, mi"),
    ("Xiaomi Redmi 13C 128GB", PHONES, 36999, 40, "Budget phone, 6.74 inch display, 50MP camera, 5000mAh battery.", "mobile, redmi, mi"),
    ("Xiaomi 14T 512GB", PHONES, 154999, 7, "Leica camera, 144Hz AMOLED display, 67W fast charging.", "mobile, mi"),
    ("Tecno Camon 30 256GB", PHONES, 64999, 0, "50MP selfie camera, 6.78 inch AMOLED display, 70W charging.", "mobile"),
    ("Infinix Hot 40i 128GB", PHONES, 32999, 35, "Budget phone, 6.56 inch display, 5000mAh battery, 8GB RAM.", "mobile"),
    ("Infinix Note 40 256GB", PHONES, 59999, 18, "6.78 inch AMOLED display, 45W charging, wireless charging.", "mobile"),
    ("Tecno Spark 20 128GB", PHONES, 34999, 22, "Budget phone, 50MP camera, 5000mAh battery, 8GB RAM.", "mobile"),
    ("Oppo A78 128GB", PHONES, 59999, 14, "6.43 inch AMOLED display, 67W SUPERVOOC charging.", "mobile"),
    ("Oppo Reno 12 256GB", PHONES, 129999, 9, "Slim design, 50MP portrait camera, 80W charging.", "mobile"),
    ("Vivo Y28 128GB", PHONES, 44999, 20, "6.68 inch display, 6000mAh battery, 44W fast charging.", "mobile"),
    ("Realme C67 128GB", PHONES, 47999, 16, "108MP camera, 6.72 inch display, 33W charging.", "mobile"),
    ("Google Pixel 8 128GB", PHONES, 189999, 4, "Best in class camera software, 7 years of updates.", "mobile, pixel"),
    # ---------------------------------------------------------------- Laptops
    ("HP 15 Core i3 8GB 256GB", LAPTOPS, 129999, 10, "15.6 inch everyday laptop for office work and study.", "notebook, computer"),
    ("HP Pavilion 15 Core i5 16GB 512GB", LAPTOPS, 219999, 6, "15.6 inch, backlit keyboard, good for office and students.", "notebook, computer"),
    ("HP Victus 15 Gaming RTX 3050", LAPTOPS, 289999, 3, "Gaming laptop, Core i5, 16GB RAM, 144Hz display.", "notebook, computer, gaming"),
    ("Dell Inspiron 15 Core i5 8GB 512GB", LAPTOPS, 199999, 8, "15.6 inch full HD, reliable everyday laptop.", "notebook, computer"),
    ("Dell Vostro 3520 Core i3 8GB", LAPTOPS, 139999, 0, "Business laptop, 15.6 inch, 256GB SSD.", "notebook, computer"),
    ("Dell Latitude 5440 Core i7 16GB", LAPTOPS, 379999, 2, "Premium business laptop, 14 inch, 512GB SSD, long battery.", "notebook, computer, business"),
    ("Lenovo IdeaPad 3 Ryzen 5 8GB 512GB", LAPTOPS, 159999, 12, "15.6 inch, good value for students.", "notebook, computer"),
    ("Lenovo IdeaPad Slim 5 Core i7 16GB", LAPTOPS, 259999, 5, "Thin and light 14 inch laptop, 512GB SSD.", "notebook, computer"),
    ("Lenovo ThinkPad E14 Core i5 16GB", LAPTOPS, 279999, 4, "Business laptop with excellent keyboard, 512GB SSD.", "notebook, computer, business"),
    ("Lenovo Legion 5 Gaming RTX 4060", LAPTOPS, 449999, 0, "High end gaming laptop, Ryzen 7, 16GB RAM, 165Hz display.", "notebook, computer, gaming"),
    ("Asus VivoBook 15 Core i3 8GB", LAPTOPS, 124999, 15, "Budget 15.6 inch laptop, 512GB SSD.", "notebook, computer"),
    ("Asus VivoBook 16 Ryzen 7 16GB", LAPTOPS, 209999, 7, "16 inch display, strong performance for the price.", "notebook, computer"),
    ("Asus TUF Gaming F15 RTX 4050", LAPTOPS, 329999, 4, "Durable gaming laptop, Core i7, 16GB RAM, 144Hz.", "notebook, computer, gaming"),
    ("Acer Aspire 5 Core i5 8GB 512GB", LAPTOPS, 174999, 9, "15.6 inch everyday laptop with fingerprint reader.", "notebook, computer"),
    ("Acer Nitro V15 Gaming RTX 4050", LAPTOPS, 309999, 0, "Gaming laptop, Core i5, 16GB RAM, 144Hz display.", "notebook, computer, gaming"),
    ("MacBook Air M2 13 inch 8GB 256GB", LAPTOPS, 289999, 5, "Apple M2 chip, fanless, up to 18 hours battery.", "apple, macbook, mac"),
    ("MacBook Air M3 13 inch 16GB 512GB", LAPTOPS, 409999, 2, "Apple M3 chip, 16GB RAM, up to 18 hours battery.", "apple, macbook, mac"),
    ("MacBook Pro M3 14 inch 512GB", LAPTOPS, 549999, 1, "Pro laptop, Liquid Retina XDR display, M3 chip.", "apple, macbook, mac"),
    ("Microsoft Surface Laptop Go 3", LAPTOPS, 239999, 3, "12.4 inch touchscreen, Core i5, light and portable.", "notebook, computer, surface"),
    ("Lenovo 100e Chromebook 4GB", LAPTOPS, 49999, 8, "Basic Chromebook for browsing and school work.", "notebook, computer, chromebook"),
    # ---------------------------------------------------------------- Chargers & Power Banks
    ("Samsung 25W USB C Fast Charger", CHARGERS, 4499, 40, "Original Samsung adapter for Galaxy phones.", "adapter, plug"),
    ("Samsung 45W Super Fast Charger", CHARGERS, 8999, 15, "Super Fast Charging 2.0 for S and Note series.", "adapter, plug"),
    ("Apple 20W USB C Power Adapter", CHARGERS, 6999, 30, "Original Apple fast charger for iPhone.", "adapter, plug, iphone charger"),
    ("Apple 35W Dual USB C Charger", CHARGERS, 12999, 0, "Charges two Apple devices at once.", "adapter, plug, iphone charger"),
    ("Anker 20W USB C Charger", CHARGERS, 3999, 25, "Compact fast charger, works with iPhone and Android.", "adapter, plug"),
    ("Anker 65W GaN Charger 3 Port", CHARGERS, 11999, 10, "Charges laptop, phone and tablet together.", "adapter, plug"),
    ("Xiaomi 33W Fast Charger", CHARGERS, 2999, 35, "Fast charger for Redmi and Xiaomi phones.", "adapter, plug, mi"),
    ("Xiaomi 67W Turbo Charger", CHARGERS, 5499, 12, "HyperCharge for supported Xiaomi phones.", "adapter, plug, mi"),
    ("Baseus 65W GaN Laptop Charger", CHARGERS, 9999, 8, "USB C charger for laptops, phones and tablets.", "adapter, plug"),
    ("Dell 65W USB C Laptop Charger", CHARGERS, 11999, 6, "Original Dell USB C laptop adapter.", "adapter, plug"),
    ("HP 65W Laptop Charger", CHARGERS, 8499, 9, "Original HP round pin laptop adapter.", "adapter, plug"),
    ("Lenovo 65W USB C Laptop Charger", CHARGERS, 8999, 0, "Original Lenovo USB C laptop adapter.", "adapter, plug"),
    ("Apple 70W USB C Power Adapter", CHARGERS, 21999, 3, "Original Apple charger for MacBook.", "adapter, plug, macbook charger"),
    ("Car Charger 30W Dual Port", CHARGERS, 2499, 20, "USB C and USB A car charger.", "adapter"),
    ("Wireless Charging Pad 15W", CHARGERS, 3999, 14, "Qi wireless charger for supported phones.", "wireless charger"),
    ("Apple MagSafe Charger", CHARGERS, 13999, 5, "Magnetic wireless charger for iPhone 12 and newer.", "wireless charger"),
    ("Anker Power Bank 10000mAh", CHARGERS, 6999, 22, "Slim power bank, about two phone charges.", "powerbank, battery pack"),
    ("Xiaomi Power Bank 20000mAh", CHARGERS, 7999, 18, "High capacity, about four phone charges, 18W.", "powerbank, battery pack, mi"),
    ("Baseus Power Bank 20000mAh 65W", CHARGERS, 12999, 0, "Can charge a laptop, with built-in display.", "powerbank, battery pack"),
    ("Laptop Power Bank 26800mAh 100W", CHARGERS, 24999, 4, "Charges USB C laptops on the go.", "powerbank, battery pack"),
    # ---------------------------------------------------------------- Audio
    ("Apple AirPods 2nd Gen", AUDIO, 32999, 10, "Wireless earbuds for iPhone, up to 24 hours with case.", "earbuds, airpod"),
    ("Apple AirPods Pro 2nd Gen", AUDIO, 69999, 4, "Active noise cancellation, USB C case.", "earbuds, airpod, noise cancelling"),
    ("Samsung Galaxy Buds FE", AUDIO, 19999, 12, "Wireless earbuds with active noise cancellation.", "earbuds"),
    ("Samsung Galaxy Buds 3 Pro", AUDIO, 54999, 0, "Premium earbuds with intelligent noise cancellation.", "earbuds"),
    ("Sony WF-C700N Earbuds", AUDIO, 29999, 6, "Compact noise cancelling earbuds.", "earbuds"),
    ("Sony WH-1000XM5 Headphones", AUDIO, 109999, 3, "Industry leading noise cancelling over-ear headphones.", "headphone, noise cancelling"),
    ("JBL Tune 520BT Headphones", AUDIO, 14999, 15, "Wireless on-ear headphones, 57 hours battery.", "headphone"),
    ("JBL Wave Buds", AUDIO, 9999, 20, "Budget wireless earbuds with deep bass.", "earbuds"),
    ("JBL Flip 6 Bluetooth Speaker", AUDIO, 34999, 7, "Portable waterproof speaker, 12 hours battery.", "speaker"),
    ("JBL Go 4 Bluetooth Speaker", AUDIO, 11999, 0, "Small portable speaker, waterproof.", "speaker"),
    ("Anker Soundcore Life P3 Earbuds", AUDIO, 14999, 9, "Noise cancelling earbuds, 35 hours with case.", "earbuds"),
    ("Anker Soundcore Motion 300 Speaker", AUDIO, 19999, 5, "Hi-res portable speaker, 13 hours battery.", "speaker"),
    ("Xiaomi Redmi Buds 5", AUDIO, 6999, 25, "Budget earbuds with noise cancellation.", "earbuds, mi"),
    ("Audionic Airbud 550", AUDIO, 3999, 30, "Affordable wireless earbuds.", "earbuds"),
    ("Audionic Solo 6 Speaker", AUDIO, 5999, 0, "Portable Bluetooth speaker with FM radio.", "speaker"),
    ("Realme Buds T110", AUDIO, 4999, 18, "Wireless earbuds, 38 hours with case.", "earbuds"),
    ("Boat Rockerz 450 Headphones", AUDIO, 6999, 10, "Wireless on-ear headphones, 15 hours battery.", "headphone"),
    ("Wired Earphones with Mic", AUDIO, 899, 60, "3.5mm wired earphones with microphone.", "handsfree, earphone"),
    ("Logitech H390 USB Headset", AUDIO, 9999, 6, "USB headset with noise cancelling mic, for calls and classes.", "headphone, headset"),
    ("RGB Gaming Headset", AUDIO, 7999, 8, "Over-ear gaming headset with mic and RGB lights.", "headphone, headset, gaming"),
    # ---------------------------------------------------------------- Accessories
    ("iPhone 15 Silicone Case", ACCESSORIES, 2999, 25, "Soft silicone case for iPhone 15.", "cover, back cover"),
    ("Samsung Galaxy A15 Back Cover", ACCESSORIES, 999, 40, "Clear protective cover for Galaxy A15.", "case, cover"),
    ("Tempered Glass Screen Protector", ACCESSORIES, 499, 100, "9H glass protector, available for most phones.", "screen guard, glass protector"),
    ("Privacy Screen Protector", ACCESSORIES, 899, 0, "Anti-spy tempered glass for most phones.", "screen guard, glass protector"),
    ("USB C to USB C Cable 1m", ACCESSORIES, 799, 80, "Fast charging and data cable.", "data cable, charging cable, wire"),
    ("USB C to Lightning Cable 1m", ACCESSORIES, 1999, 45, "Fast charging cable for iPhone.", "data cable, iphone cable, charging cable, wire"),
    ("Micro USB Cable 1m", ACCESSORIES, 399, 50, "Charging cable for older Android phones.", "data cable, charging cable, wire"),
    ("3 in 1 Charging Cable", ACCESSORIES, 1299, 30, "USB C, Lightning and Micro USB in one cable.", "data cable, charging cable, wire"),
    ("Logitech M170 Wireless Mouse", ACCESSORIES, 3499, 25, "Reliable wireless mouse with USB receiver.", "mouse"),
    ("Logitech MK270 Wireless Keyboard and Mouse", ACCESSORIES, 7999, 12, "Wireless keyboard and mouse combo.", "keyboard"),
    ("Laptop Backpack 15.6 inch", ACCESSORIES, 4999, 20, "Padded backpack for laptops up to 15.6 inch.", "laptop bag, bag"),
    ("Laptop Sleeve 14 inch", ACCESSORIES, 2499, 0, "Slim padded sleeve for 13 to 14 inch laptops.", "laptop bag, cover"),
    ("Laptop Cooling Pad", ACCESSORIES, 3999, 10, "Cooling stand with two fans for laptops.", "cooler, stand"),
    ("USB C Hub 7 in 1", ACCESSORIES, 6999, 9, "HDMI, USB A, SD card and USB C charging ports.", "dongle, adapter, multiport"),
    ("SanDisk 64GB USB Flash Drive", ACCESSORIES, 1999, 40, "USB 3.0 flash drive.", "pendrive, usb drive"),
    ("SanDisk 128GB Micro SD Card", ACCESSORIES, 3499, 30, "Memory card for phones and cameras.", "memory card, sd card"),
    ("Samsung T7 1TB Portable SSD", ACCESSORIES, 29999, 4, "Fast external SSD, USB C.", "hard drive, external drive"),
    ("Car Phone Holder", ACCESSORIES, 1499, 22, "Dashboard or vent mount for phones.", "mobile stand, stand"),
    ("Ring Light with Tripod", ACCESSORIES, 3999, 8, "10 inch ring light with phone holder.", "tripod"),
    ("Bluetooth Selfie Stick Tripod", ACCESSORIES, 2499, 0, "Selfie stick and tripod with wireless remote.", "tripod"),
    # ---------------------------------------------------------------- More phones (added later: new IDs go
    # at the end so existing product IDs never change)
    ("iPhone 16 Pro 256GB", PHONES, 479999, 4, "A18 Pro chip, 6.3 inch display, 5x telephoto camera, titanium body.", "apple, mobile"),
    ("iPhone 16 Pro Max 256GB", PHONES, 549999, 0, "Largest iPhone, 6.9 inch display, A18 Pro chip, best battery life.", "apple, mobile, promax"),
    ("iPhone 16 Plus 128GB", PHONES, 419999, 3, "6.7 inch display, A18 chip, long battery life.", "apple, mobile"),
    ("iPhone 16e 128GB", PHONES, 259999, 7, "Most affordable iPhone 16 model, A18 chip, 48MP camera.", "apple, mobile"),
    ("iPhone 15 Pro Max 256GB", PHONES, 519999, 2, "6.7 inch display, A17 Pro chip, 5x telephoto camera.", "apple, mobile, promax"),
    ("iPhone 15 Plus 128GB", PHONES, 369999, 5, "6.7 inch display, 48MP camera, all-day battery.", "apple, mobile"),
    ("iPhone 14 128GB", PHONES, 239999, 9, "6.1 inch display, A15 chip, crash detection.", "apple, mobile"),
    ("iPhone SE 128GB", PHONES, 149999, 6, "Compact 4.7 inch iPhone with Touch ID home button.", "apple, mobile"),
    ("Samsung Galaxy S24 FE 256GB", PHONES, 179999, 8, "Flagship features for less, 6.7 inch AMOLED, Galaxy AI.", "mobile, galaxy"),
    ("Samsung Galaxy Z Flip 6 256GB", PHONES, 349999, 0, "Foldable flip phone, 50MP camera, Galaxy AI.", "mobile, galaxy, foldable"),
    ("Samsung Galaxy A55 256GB", PHONES, 129999, 10, "6.6 inch AMOLED display, metal frame, water resistant.", "mobile, galaxy"),
    ("Samsung Galaxy A06 64GB", PHONES, 27999, 30, "Entry level phone, 6.7 inch display, 5000mAh battery.", "mobile, galaxy"),
    ("Google Pixel 9 256GB", PHONES, 259999, 3, "Google Tensor G4, excellent camera, 7 years of updates.", "mobile, pixel"),
    ("OnePlus 12 256GB", PHONES, 239999, 4, "Snapdragon 8 Gen 3, 100W charging, Hasselblad camera.", "mobile, one plus"),
    ("Xiaomi Redmi Note 13 Pro 256GB", PHONES, 89999, 15, "200MP camera, 6.67 inch AMOLED display, 67W charging.", "mobile, redmi, mi"),
    # ---------------------------------------------------------------- More laptops
    ("MacBook Air M1 13 inch 8GB 256GB", LAPTOPS, 219999, 6, "Most affordable MacBook, Apple M1 chip, fanless.", "apple, macbook, mac"),
    ("MacBook Air M3 15 inch 16GB 512GB", LAPTOPS, 469999, 3, "Large 15 inch display, Apple M3 chip, very thin.", "apple, macbook, mac"),
    ("MacBook Pro M4 14 inch 16GB 512GB", LAPTOPS, 599999, 2, "Apple M4 chip, Liquid Retina XDR display, Thunderbolt 4.", "apple, macbook, mac"),
    ("MacBook Pro M4 Pro 16 inch 24GB 512GB", LAPTOPS, 899999, 0, "Most powerful MacBook for video and design work.", "apple, macbook, mac"),
    ("Dell XPS 13 Core Ultra 7 16GB", LAPTOPS, 429999, 2, "Premium ultra-thin 13 inch laptop, 512GB SSD.", "notebook, computer"),
    ("Dell G15 Gaming RTX 4050", LAPTOPS, 319999, 4, "Gaming laptop, Core i7, 16GB RAM, 165Hz display.", "notebook, computer, gaming"),
    ("HP EliteBook 840 G10 Core i7 16GB", LAPTOPS, 399999, 3, "Business laptop, 14 inch, strong security features.", "notebook, computer, business"),
    ("HP Envy x360 Core i7 16GB", LAPTOPS, 309999, 0, "2 in 1 touchscreen convertible laptop.", "notebook, computer, touchscreen"),
    ("Lenovo Yoga 7i Core i7 16GB", LAPTOPS, 289999, 4, "2 in 1 touchscreen laptop with pen support.", "notebook, computer, touchscreen"),
    ("Asus Zenbook 14 OLED Core Ultra 5", LAPTOPS, 269999, 5, "Light 14 inch laptop with OLED display, 16GB RAM.", "notebook, computer"),
    ("Asus ROG Strix G16 RTX 4070", LAPTOPS, 569999, 0, "High end gaming laptop, Core i9, 240Hz display.", "notebook, computer, gaming"),
    ("Acer Swift Go 14 Core Ultra 5", LAPTOPS, 229999, 6, "Thin 14 inch laptop, OLED display, 16GB RAM.", "notebook, computer"),
    ("MSI Thin GF63 Gaming RTX 2050", LAPTOPS, 199999, 7, "Budget gaming laptop, Core i5, 144Hz display.", "notebook, computer, gaming"),
    ("Huawei MateBook D15 Core i5 8GB", LAPTOPS, 169999, 5, "15.6 inch everyday laptop with fingerprint power button.", "notebook, computer"),
]


def build_dataframe() -> pd.DataFrame:
    """Turn the PRODUCTS list into a table, giving each product an id (P001, P002, ...)."""
    rows = [
        {
            "product_id": f"P{i:03d}",
            "name": name,
            "category": category,
            "price": price,
            "qty": qty,
            "description": desc,
            "aliases": aliases,
        }
        for i, (name, category, price, qty, desc, aliases) in enumerate(PRODUCTS, start=1)
    ]
    return pd.DataFrame(rows)


def write_products(path: Path = OUT, force: bool = False) -> Path:
    """Write the sample catalog to products.xlsx (won't overwrite unless force=True)."""
    if path.exists() and not force:
        print(f"{path} already exists (use --force to overwrite).")
        return path
    path.parent.mkdir(parents=True, exist_ok=True)
    df = build_dataframe()
    assert df.product_id.is_unique and df.name.is_unique
    df.to_excel(path, index=False, sheet_name="products")
    print(f"Wrote {len(df)} products to {path}")
    return path


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--force", action="store_true", help="overwrite existing file")
    ap.add_argument("--out", type=Path, default=OUT)
    args = ap.parse_args()
    write_products(args.out, args.force)
    sys.exit(0)
