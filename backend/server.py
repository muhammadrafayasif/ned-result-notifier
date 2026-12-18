from email.message import EmailMessage
from email.utils import formataddr
import httpx, asyncio, os, dotenv, aiosmtplib, uuid, json, logging
from fastapi import BackgroundTasks, FastAPI, HTTPException, Response, Header
from fastapi.middleware.cors import CORSMiddleware
from motor.motor_asyncio import AsyncIOMotorClient
from pydantic import BaseModel
import traceback
from lxml import html
from redis import asyncio as redis
from collections import defaultdict
from urllib.parse import urljoin
dotenv.load_dotenv()
logger = logging.getLogger(__name__)

# CONSTANTS
DEPTS = {0: 'Architecture', 1: 'Physics', 2: 'Artificial Intelligence', 3: 'Computational Finance', 4: 'Computer Science', 5: 'Computer Science (TIEST)', 6: 'Cyber Security', 7: 'Data Science', 8: 'Development Studies', 9: 'Economics & Finance', 10: 'English Linguistics', 11: 'Gaming and Animation', 12: 'Chemistry', 13: 'Management Sciences', 14: 'Textile Sciences', 15: 'Automotive Engg.', 16: 'Bio-Medical Engg.', 17: 'Chemical Engg.', 18: 'Civil Engg.', 19: 'Civil Engg. (TIEST)', 20: 'Computer Systems Engg.', 21: 'Construction Engg.', 22: 'Electrical Engg.', 23: 'Electronics Engg.', 24: 'Food Engg.', 25: 'Industrial & Manufacturing Engg.', 26: 'Materials Engg.', 27: 'Mechanical Engg.', 28: 'Metallurgical Engg.', 29: 'Petroleum Engg.', 30: 'Polymer & Petrochemical Engg.', 31: 'Software Engg.', 32: 'Telecommunications Engg.', 33: 'Textile Engg.', 34: 'Urban Engg.'}
YEARS = {1: '1st', 2: '2nd', 3: '3rd', 4: '4th', 5: '5th'}

# DB INITIALIZATION
mongo_client = None
db = None
col = None
redis_client = None
GET_DETAILS_CACHE_KEY = "get_details:latest"
GET_DETAILS_CACHE_TTL = 60 * 60 * 24
CHECK_RESULTS_LOCK_KEY = "check_results:lock"
CHECK_RESULTS_LOCK_TTL = 60 * 60

async def get_mongo_collection():
    global mongo_client, db, col
    if mongo_client is None:
        mongo_client = AsyncIOMotorClient(os.getenv('MONGODB_URL'))
        db = mongo_client['users']
        col = db['users']
    return col

async def get_redis_client():
    global redis_client
    if redis_client is not None:
        return redis_client

    redis_url = os.getenv("REDIS_URL")
    redis_client = redis.from_url(redis_url, encoding="utf-8", decode_responses=True)
    return redis_client

# FASTAPI CODE
class User(BaseModel):
    email : str
    department: int
    year: int
    examName: str

app = FastAPI()

app.add_middleware(
    CORSMiddleware,
    allow_origins=["http://localhost:5173", "https://neduet-result-notifier.vercel.app"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

@app.post("/insert_user")
async def store_details(data : User, x_app_key: str | None = Header(default=None, alias="X-App-Key")):
    if 'neduet.edu.pk' not in data.email:
        raise HTTPException(403, "You can only use your cloud NEDUET email address :/")
    
    if x_app_key != os.getenv("SERVER_KEY"):
        raise HTTPException(status_code=403, detail="Forbidden :(")

    try:
        col = await get_mongo_collection()
        if await col.find_one({"email": data.email}): 
            raise HTTPException(409, "The following email already exists in the database. O_O")
        else: 
            uniqueID = str(uuid.uuid4())
            await send_email(data.department, data.year, uniqueID, data.examName, first_time=True, bcc=[data.email])
            await col.insert_one({"email": data.email, "department": int(data.department), "year": int(data.year), "examName": data.examName, "uniqueID": uniqueID, "notify": True})
            return Response(status_code=200)
    
    except HTTPException as e:
        raise e
    
    except Exception as e:
        logger.exception("Unhandled exception occurred")
        raise HTTPException(500, "Something went wrong :/, try again in a while...")
    
@app.get("/remove_user")
async def remove_user(id : str, x_app_key: str | None = Header(default=None, alias="X-App-Key")):
    if x_app_key != os.getenv("SERVER_KEY"):
        raise HTTPException(status_code=403, detail="Forbidden :(")

    col = await get_mongo_collection()
    user = await col.delete_one({"uniqueID": id})
    if user.deleted_count == 1:
        return Response(status_code=200, content="User successfully deleted.")
    else:
        raise HTTPException(status_code=500, detail="Failed to delete user.")
    
    
@app.get("/get_details")
async def get_details(x_app_key: str | None = Header(default=None, alias="X-App-Key")):
    if x_app_key != os.getenv("SERVER_KEY"):
        raise HTTPException(status_code=403, detail="Forbidden :(")

    cache = await get_redis_client()
    if cache is not None:
        try:
            cached_value = await cache.get(GET_DETAILS_CACHE_KEY)
            if cached_value:
                return json.loads(cached_value)
        except Exception:
            cache = None

    async with httpx.AsyncClient(timeout=10) as client:
        resp = await client.get('https://www.neduet.edu.pk/examination_results')
        webpage = resp.content
    
        doc = html.fromstring(webpage)

        bachelors_section = doc.xpath('//div[@id="Bachelors"]')[0]
        table = bachelors_section.xpath('following-sibling::table[1]')[0]

        text = table.xpath('.//thead/tr[1]/th')[0].text_content()

        results_released = table.xpath(
            ".//td[normalize-space(.) = '-'] | .//th[normalize-space(.) = '-']"
        )

        EXAM = text.split('(')[1].split(')')[0].strip()

    payload = {'all_results_released' : len(results_released) >= 140, 'exam_name': EXAM.title()}

    if cache is not None:
        try:
            await cache.setex(GET_DETAILS_CACHE_KEY, GET_DETAILS_CACHE_TTL, json.dumps(payload))
        except Exception:
            pass

    return payload

@app.post("/check_results")
async def check_results(background_tasks: BackgroundTasks, x_app_key: str | None = Header(default=None, alias="X-App-Key")):
    if x_app_key != os.getenv("SERVER_KEY"):
        raise HTTPException(status_code=403, detail="Forbidden :(")

    cache = await get_redis_client()
    if cache is not None:
        try:
            lock_acquired = await cache.set(CHECK_RESULTS_LOCK_KEY, "running", ex=CHECK_RESULTS_LOCK_TTL, nx=True)
            if not lock_acquired:
                return Response(status_code=202, content="Results check is already running.")
        except Exception:
            cache = None

    background_tasks.add_task(process_check_results)
    return Response(status_code=202, content="Results check queued.")

async def download_attachment(client, url, retries=4):
    for attempt in range(retries):
        try:
            response = await client.get(
                url,
                headers={
                    "User-Agent": (
                        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                        "AppleWebKit/537.36 Chrome/131.0.0.0 Safari/537.36"
                    ),
                    "Accept": "image/avif,image/webp,image/apng,image/*,*/*;q=0.8",
                },
                follow_redirects=True,
            )

            response.raise_for_status()
            return response

        except httpx.TransportError as e:
            if attempt == retries - 1:
                logger.exception(
                    "Attachment download failed after %s attempts: %s",
                    retries,
                    url,
                )
                raise

            wait_time = 2 ** attempt

            logger.warning(
                "Attachment download attempt %s/%s failed: %s. "
                "Retrying in %s seconds.",
                attempt + 1,
                retries,
                e,
                wait_time,
            )

            await asyncio.sleep(wait_time)

async def process_check_results():
    try:
        col = await get_mongo_collection()

        # Fetch examination results page.
        async with httpx.AsyncClient(timeout=10) as client:
            resp = await client.get(
                'https://www.neduet.edu.pk/examination_results'
            )
            resp.raise_for_status()
            webpage = resp.content

        doc = html.fromstring(webpage)

        # Locate the undergraduate results table.
        bachelors_section = doc.xpath('//div[@id="Bachelors"]')

        if not bachelors_section:
            raise ValueError("Bachelor's section not found")

        tables = bachelors_section[0].xpath(
            'following-sibling::table[1]'
        )
        if not tables:
            raise ValueError("Bachelor's results table not found")

        table = tables[0]
        # Extract results, indexed by department name.
        images = {}
        for tr in table.xpath('./tbody/tr'):
            cells = tr.xpath('./td')

            if not cells:
                continue

            department_name = cells[0].text_content().strip()

            # Ignore departments not present in our mapping.
            if department_name not in DEPTS.values():
                continue

            row = []
            # Remaining cells represent First to Fifth Year.
            for td in cells[1:]:
                links = [
                    urljoin(
                        'https://www.neduet.edu.pk',
                        a.get('href')
                    )
                    for a in td.xpath('.//a[@href]')
                ]

                row.append(links)

            # Ensure exactly five year columns.
            row = (row + [[] for _ in range(5)])[:5]
            images[department_name] = row

        # Group users by department and year.
        grouped_users = defaultdict(list)

        users = col.find({'notify': True})
        async for user in users:
            department = user.get('department')
            year = user.get('year')

            # Validate department and year.
            if department not in DEPTS or year not in YEARS:
                continue

            department_name = DEPTS[department]
            year_index = year - 1

            # Get results for this department and year.
            department_results = images.get(department_name)

            if not department_results:
                continue

            results = department_results[year_index]

            # Only notify users if results are available.
            if results:
                grouped_users[(department, year)].append(user)

        users_to_update = []
        # Send one email per department/year group.
        for (department, year), group in grouped_users.items():

            first_user = group[0]

            department_name = DEPTS[department]
            year_label = YEARS[year]

            bcc = [
                user['email']
                for user in group
            ]
            attachment_urls = images[department_name][year - 1]
            try:
                await send_email(
                    department,
                    year,
                    first_user['uniqueID'],
                    first_user['examName'],
                    attachment_urls=attachment_urls,
                    bcc=bcc
                )
                # Mark group users for update only after success.
                users_to_update.extend(
                    user['_id'] for user in group
                )

                print(
                    f"Email sent successfully for "
                    f"{department_name} ({year_label} Year) "
                    f"to {len(group)} users."
                )

            except Exception as e:
                print(
                    f"Failed sending email for "
                    f"{department_name}, {year_label} Year: {e}"
                )
                traceback.print_exc()

        # Update users whose emails were successfully sent.
        if users_to_update:
            await col.update_many(
                {'_id': {'$in': users_to_update}},
                {'$set': {'notify': False}}
            )
            # Preserve the original cleanup behavior.
            await col.delete_many({'notify': False})

    except Exception as e:
        print(f"Error processing examination results: {e}")

    finally:
        cache = await get_redis_client()

        if cache is not None:
            try:
                await cache.delete(CHECK_RESULTS_LOCK_KEY)
            except Exception:
                pass

async def send_email(department, year, uniqueID, examName, attachment_urls = None, first_time = False, bcc = []):
    department = DEPTS[department]
    year = YEARS[year]

    msg = EmailMessage()
    msg['Subject'] = "NEDUET Results Confirmation" if first_time else f"{year} Year Results are Released!"
    msg['From'] = formataddr(
        ("ResultsBot", "ned.resultnotifier@moraph.dev")
    )
    msg['To'] = formataddr(
        (f"All {department} Students, {year} Year",
        "ned.resultnotifier@moraph.dev")
    ) if not first_time else "ned.resultnotifier@moraph.dev"
    if (bcc): msg['Bcc'] = ', '.join(bcc)

    if not first_time:
        msg.set_content(f"""
Hello, <br><br>

The results for the <b>Department of {department}, {year} Year</b> for the <b>{examName.title()}</b> have been officially released on the NEDUET website.
You can view your results from here (https://www.neduet.edu.pk/examination_results) or from the attachments provided.
<br><br>
If this tool was helpful for you, please feel free to star the repository over here (https://github.com/muhammadrafayasif/ned-result-notifier).<br>
Contributions of any kind are welcome and encouraged!
<br>
Congratulations and best of luck for your next steps!
<br><br>
Regards, <br>
ResultsBot
""", subtype="html")
    else:
        msg.set_content(f"""
Hello, <br><br>

You will be notified as soon as the results for the <b>Department of {department}, {year} Year</b> for the <b>{examName.title()}</b> are released officially on the NEDUET website. 
<br><br>
Feel free to star the repository over here (https://github.com/muhammadrafayasif/ned-result-notifier), all contributions are welcome! <br><br>
Accidentally chose the wrong details? Click <a href="https://neduet-result-notifier.vercel.app/user?id={uniqueID}">here</a> to remove yourself from the database <br><br>
Regards, <br>
ResultsBot
""", subtype="html")
    if attachment_urls:
        async with httpx.AsyncClient(
            timeout=httpx.Timeout(
                connect=20.0,
                read=60.0,
                write=30.0,
                pool=20.0
            ),
            limits=httpx.Limits(
                max_connections=5,
                max_keepalive_connections=0
            ),
            follow_redirects=True,
            http2=False,
        ) as client:
            for n, url in enumerate(attachment_urls):
                logger.info(
                    "Downloading attachment %s/%s: %s",
                    n + 1,
                    len(attachment_urls),
                    url
                )
                resp = await download_attachment(client, url)
                content_type = resp.headers.get(
                    "content-type",
                    "application/octet-stream"
                ).split(";")[0]
                maintype, subtype = content_type.split("/", 1)
                filename = url.split("/")[-1].split("?")[0]
                msg.add_attachment(
                    resp.content,
                    maintype=maintype,
                    subtype=subtype,
                    filename=filename or f"attachment_{n+1}"
                )

    await aiosmtplib.send(
        msg,
        hostname=os.getenv("HOST"),
        port=587,
        start_tls=True,
        username=os.getenv("USERNAME"),
        password=os.getenv("APP_KEY")
    )