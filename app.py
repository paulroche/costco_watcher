import os
import sys
import requests
import smtplib
import re
import logging
from datetime import datetime, timedelta
from email.mime.text import MIMEText
from email.mime.multipart import MIMEMultipart
from flask import Flask, render_template, request, redirect, url_for
from tinydb import TinyDB, Query
from apscheduler.schedulers.background import BackgroundScheduler
from prometheus_client import Gauge, generate_latest, CONTENT_TYPE_LATEST

# Configure logging
log_level = os.environ.get('LOG_LEVEL', 'INFO').upper()
logging.basicConfig(level=logging.INFO, format='%(asctime)s - %(levelname)s - %(message)s')

logger = logging.getLogger(__name__)
if log_level != 'DEBUG':
    logger.setLevel(logging.WARNING)
else:
    logger.setLevel(logging.DEBUG)
    logging.getLogger('apscheduler').setLevel(logging.DEBUG)

app = Flask(__name__)
db = TinyDB('data/db.json')
products_table = db.table('products')

# --- Prometheus Metrics ---
inventory_gauge = Gauge('costco_watcher', 'Costco product inventory status',
                        labelnames=['name', 'itemnumber'])

# --- Helper to Generate Costco URL ---
def generate_costco_url(name, item_number):
    # Create a URL-friendly slug from the name
    slug = re.sub(r'[^a-zA-Z0-9]+', '-', name).strip('-').lower()
    return f"https://www.costco.{CONFIG['country']}/{slug}.product.{item_number}.html"

# --- Environment Configuration ---
def get_config():
    conf = {
        'country': os.environ.get('COUNTRY_CODE', 'CA'),
        'locale': os.environ.get('LOCALE','BC'),
        'postal': os.environ.get('POSTAL_CODE', 'H0H0H0'),
        'ua': os.environ.get('USER_AGENT', 'Mozilla/5.0 (Macintosh; Intel Mac OS X 10.15; rv:148.0) Gecko/20100101 Firefox/148.0'),
        'smtp_host': os.environ.get('SMTP_SERVER'),
        'smtp_port': int(os.environ.get('SMTP_PORT', 587)),
        'smtp_user': os.environ.get('SMTP_USER', None),
        'smtp_pass': os.environ.get('SMTP_PASS', None),
        'from_email': os.environ.get('FROM_EMAIL'),
        'default_to': os.environ.get('DEFAULT_NOTIFY_EMAIL'),
        'interval': int(os.environ.get('DEFAULT_INTERVAL', 24))
    }
    
    required_keys = ['from_email', 'default_to', 'smtp_host']
    missing = [k for k in required_keys if not conf[k]]
    if missing:
        logger.error(f"Missing environment variables: {', '.join(missing)}")
        sys.exit(1)
    return conf

CONFIG = get_config()
scheduler = BackgroundScheduler()

# --- Helper Functions ---
def get_metric_value(status):
    """Convert status to Prometheus metric value: 1=INSTOCK, 0=NOSTOCK, -1=UNKNOWN/PENDING"""
    return 1 if status == "INSTOCK" else (0 if status == "NOSTOCK" else -1)

def update_product_metric(name, item_number, status):
    """Update Prometheus metric for a product"""
    inventory_gauge.labels(name=name, itemnumber=item_number).set(get_metric_value(status))

def parse_interval(interval_str, default=None):
    """Parse and validate interval in hours (1-168)"""
    if default is None:
        default = CONFIG['interval']
    if not interval_str:
        return default
    try:
        hours = int(interval_str.strip())
        if not 1 <= hours <= 168:
            raise ValueError("Interval must be between 1 and 168 hours")
        return hours
    except (ValueError, AttributeError):
        return None

def calculate_next_run_time(last_check, interval_hours):
    """Calculate when the next check should run"""
    if last_check == 'Never':
        return datetime.now()
    last_dt = datetime.strptime(last_check, "%Y-%m-%d %H:%M:%S")
    next_run = last_dt + timedelta(hours=interval_hours)
    return datetime.now() if next_run < datetime.now() else next_run

def log_scheduler_state():
    """Log current scheduler state"""
    jobs = scheduler.get_jobs()
    if not jobs:
        logger.debug("Scheduler: No jobs scheduled")
        return
    logger.debug(f"Scheduler: {len(jobs)} job(s) scheduled:")
    for job in jobs:
        logger.debug(f"  - {job.id}: next run at {job.next_run_time}")

# --- Core Logic ---
def send_email(product, api_data):
    logger.debug(f"Attempting to send email for product: {product['name']}")
    target_email = product.get('override_email') or CONFIG['default_to']
    ship_data = api_data.get('shipmodeDates', [{}])[0]
    product_url = generate_costco_url(product['name'], product['itemNumber'])
    
    msg = MIMEMultipart("alternative")
    msg['Subject'] = f"Costco In-Stock Alert: {product['name']}"
    msg['From'] = CONFIG['from_email']
    msg['To'] = target_email

    html = render_template('email.html', 
                           name=product['name'], 
                           itemNumber=product['itemNumber'], 
                           url=product_url,
                           avail=ship_data.get('supplierAvailabilityDate', 'N/A'),
                           delivery=ship_data.get('estimatedDeliveryDate', 'N/A'))
    
    msg.attach(MIMEText(html, "html"))
    try:
        with smtplib.SMTP(CONFIG['smtp_host'], CONFIG['smtp_port']) as server:
            server.starttls()
            if CONFIG['smtp_user'] and CONFIG['smtp_pass']:
                server.login(CONFIG['smtp_user'], CONFIG['smtp_pass'])
            server.sendmail(CONFIG['from_email'], target_email, msg.as_string())
        logger.debug(f"Email sent successfully to {target_email}")
    except Exception as e:
        logger.error(f"SMTP Error: {e}")

def check_stock(doc_id):
    with app.app_context():
        product = products_table.get(doc_id=doc_id)
        if not product: return
        
        url = f"https://ecom-api.costco.com/ebusiness/inventory/v1/inventorylevels/availability/v2/{product['itemNumber']}"
        params = {
            'destinationState': CONFIG['locale'],
            'destinationPostalCode': CONFIG['postal'],
            'destinationCountryCode': CONFIG['country'],
            'orderItemId': 0, 'shippingCodes': 'UPG', 'action': 'EDD', 'quantity': 1
        }
        headers = {
            'User-Agent': CONFIG['ua'],
            'Referer': f'https://www.costco.{CONFIG["country"].lower()}/',
            'client-identifier': '481b1aec-aa3b-454b-b81b-48187e28f205',
            'costco.service': 'restInventory', 'costco.env': 'ECOM'
        }

        try:
            resp = requests.get(url, params=params, headers=headers, timeout=15).json()
            status = resp.get('availability', 'UNKNOWN')
            previous_status = product.get('last_status', 'UNKNOWN')
            products_table.update({
                'last_check': datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                'last_status': status
            }, doc_ids=[doc_id])
            logger.info(f"Checked {product['name']} (item {product['itemNumber']}): Status = {status}")
            update_product_metric(product['name'], product['itemNumber'], status)
            if status == "INSTOCK" and previous_status != "INSTOCK":
                logger.debug(f"Product {product['name']} (item {product['itemNumber']}) is in stock, sending email")
                send_email(product, resp)
        except Exception as e:
            logger.error(f"Check failed for {product['itemNumber']}: {e}")

# --- Routes ---
@app.route('/')
def index():
    prods = products_table.all()
    for p in prods: 
        p['id'] = p.doc_id
        p['dynamic_url'] = generate_costco_url(p['name'], p['itemNumber'])
        interval_hours = int(p.get('override_interval') or CONFIG['interval'])
        if p['last_check'] == 'Never':
            p['next_check'] = 'Pending'
        else:
            next_run = calculate_next_run_time(p['last_check'], interval_hours)
            p['next_check'] = next_run.strftime("%Y-%m-%d %H:%M:%S")
    return render_template('index.html', products=prods, config=CONFIG)

@app.route('/add', methods=['POST'])
def add():
    interval_hours = parse_interval(request.form.get('interval'))
    if interval_hours is None:
        return redirect('/')
    
    item_number = request.form.get('itemNumber').strip()
    product_name = request.form.get('name').strip()

    doc_id = products_table.insert({
        'itemNumber': item_number,
        'name': product_name,
        'override_interval': interval_hours if request.form.get('interval') else None,
        'override_email': request.form.get('email'),
        'last_status': 'PENDING',
        'last_check': 'Never'
    })

    scheduler.add_job(check_stock, 'interval', minutes=interval_hours * 60, args=[doc_id], id=f"job_{doc_id}")
    scheduler.wakeup()
    update_product_metric(product_name, item_number, 'PENDING')
    log_scheduler_state()
    check_stock(doc_id)
    return redirect('/')

@app.route('/check_all')
def check_all():
    for p in products_table.all():
        check_stock(p.doc_id)
    return redirect('/')

@app.route('/check/<int:doc_id>')
def check_one(doc_id):
    check_stock(doc_id)
    return redirect('/')

@app.route('/delete/<int:doc_id>')
def delete(doc_id):
    product = products_table.get(doc_id=doc_id)
    products_table.remove(doc_ids=[doc_id])
    if scheduler.get_job(f"job_{doc_id}"):
        scheduler.remove_job(f"job_{doc_id}")
    # Remove Prometheus metric for deleted product
    if product:
        inventory_gauge.remove(product['name'], product['itemNumber'])
    log_scheduler_state()
    return redirect('/')

@app.route('/metrics')
def metrics():
    return generate_latest(), 200, {'Content-Type': CONTENT_TYPE_LATEST}

if __name__ == '__main__':
    for p in products_table.all():
        interval_val = p.get('override_interval')
        if interval_val:
            interval_val = int(interval_val)
            # Migrate old minute-based intervals to hours
            if interval_val > 168:
                interval_val = interval_val // 60
                products_table.update({'override_interval': interval_val}, doc_ids=[p.doc_id])
        else:
            interval_val = CONFIG['interval']

        next_run = calculate_next_run_time(p['last_check'], interval_val)
        scheduler.add_job(check_stock, 'interval', minutes=interval_val * 60,
                         args=[p.doc_id], id=f"job_{p.doc_id}", next_run_time=next_run)
        update_product_metric(p['name'], p['itemNumber'], p.get('last_status', 'UNKNOWN'))

    scheduler.start()
    log_scheduler_state()
    app.run(host='0.0.0.0', port=5000)
