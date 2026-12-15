# คู่มือเชื่อมต่อหน้าเว็บซื้อเมลแบบไม่ต้องล็อกอิน (Guest Checkout API)

สำหรับเว็บหน้าร้านที่ต้องการให้ลูกค้า **เลือกจำนวนเมล → สแกน QR จ่ายเงิน → รับอีเมลทันทีโดยไม่ต้องสมัครสมาชิก/ล็อกอิน**

---

## การตั้งค่า (`.env` ของ `team-mail web`)
```env
STORE_API_KEY=your-secret-store-key
PAYMENT_GATEWAY_URL=http://127.0.0.1:3000/api/v1
PAYMENT_GATEWAY_API_KEY=your-gateway-key
```
> - ฝั่ง `payment-service` ตั้งใน `API_KEYS=...,TEAM_MAIL:your-gateway-key` ส่วนฝั่ง `team-mail` แนะนำใส่เฉพาะ `your-gateway-key` ล้วน (หากใส่ติด `TEAM_MAIL:` ระบบจะตัด prefix ให้อัตโนมัติ)
> - ทุกคำขอ Store API ต้องส่ง Header: `X-Store-API-Key: <STORE_API_KEY>` (ควรเรียกจาก Backend/API route ของเว็บหน้าร้าน ไม่ควรฝังคีย์ไว้ในโค้ดฝั่ง Browser โดยตรง)

---

## 1. ดูราคาและสต็อกคงเหลือ (`GET /api/v1/store/catalog`)
```js
const res = await fetch('http://127.0.0.1:8001/api/v1/store/catalog', {
  headers: { 'X-Store-API-Key': process.env.STORE_API_KEY },
});
const { price_units, available_emails, bank_rate_satang } = await res.json();
```

---

## 2. สร้างบิล Guest Checkout (`POST /api/v1/store/guest-checkout`)
```js
const res = await fetch('http://127.0.0.1:8001/api/v1/store/guest-checkout', {
  method: 'POST',
  headers: {
    'Content-Type': 'application/json',
    'X-Store-API-Key': process.env.STORE_API_KEY,
  },
  body: JSON.stringify({
    quantity: 5,
    payment_method: 'BANK_TRANSFER', // หรือ 'USDT_BEP20'
    customer_name: 'ลูกค้าหน้าเว็บ',
    customer_ip: '203.0.113.10', // แนะนำส่ง IP ลูกค้าจริงเพื่อใช้ร่วมกับ 1-IP Pending Lock
  }),
});
const data = await res.json();
// data.gateway_order_id -> เก็บไว้สำหรับเช็กสถานะ
// data.payment.qrDataUrl -> รูป QR PromptPay (data:image/png;base64,...)
// data.payment.uniqueAmountBaht -> ยอดจำนวนเต็มบาทที่ต้องโอน (เช่น "52.00" หรือ "53.00" หากยอดชนกันจะบวกเพิ่มเท่านั้น)
```

---

## 3. เช็กสถานะ & รับอีเมลอัตโนมัติ (`GET /api/v1/store/guest-checkout/{gateway_order_id}`)
ให้หน้าเว็บ Poll ทุก 3–5 วินาที (หรือกดปุ่ม "ตรวจสอบการโอนเงิน"):
```js
const statusRes = await fetch(
  `http://127.0.0.1:8001/api/v1/store/guest-checkout/${gatewayOrderId}`,
  { headers: { 'X-Store-API-Key': process.env.STORE_API_KEY } },
);
const result = await statusRes.json();

if (result.status === 'PAID') {
  // result.order.emails -> ["mail1@example.com", "mail2@example.com", ...]
  // ปลอดภัยต่อการเรียกซ้ำ (Idempotent): กดรีเฟรชหน้าเว็บหรือเช็กซ้ำจะได้ออเดอร์เดิม ไม่ตัดสต็อกเบิ้ล
}
```
