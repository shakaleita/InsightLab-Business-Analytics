APP_TITLE = 'InsightLab'
from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, Field, field_validator
from typing import Any
import sqlite3, os
from contextlib import contextmanager
from pathlib import Path

DB = Path(os.environ.get("APP_DB", str(Path(__file__).parent / "app.db")))
app = FastAPI(title=APP_TITLE, version="0.3.0")

@contextmanager
def db():
    con = sqlite3.connect(DB, timeout=10)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA foreign_keys=ON")
    try:
        yield con
        con.commit()
    except Exception:
        con.rollback()
        raise
    finally:
        con.close()

def rows(cursor):
    return [dict(r) for r in cursor.fetchall()]

def setup(sql):
    with db() as con:
        con.executescript(sql)

@app.get("/api/health")
def health():
    return {"ok": True, "service": APP_TITLE}


from fastapi import UploadFile,File
import csv,io
setup("""CREATE TABLE IF NOT EXISTS records(id INTEGER PRIMARY KEY,date TEXT NOT NULL,region TEXT NOT NULL,product TEXT NOT NULL,revenue REAL NOT NULL,units INTEGER NOT NULL);""")
class Record(BaseModel):
    date:str
    region:str=Field(min_length=1,max_length=100)
    product:str=Field(min_length=1,max_length=100)
    revenue:float = Field(ge=0,le=1_000_000_000,allow_inf_nan=False)
    units:int = Field(ge=0,le=1_000_000)

    @field_validator('date')
    @classmethod
    def validate_date(cls,value:str):
        from datetime import date
        if len(value)!=10 or date.fromisoformat(value).isoformat()!=value:
            raise ValueError('Use valid ISO date YYYY-MM-DD')
        return value
@app.get('/api/items')
def items():
    with db() as c:return rows(c.execute('SELECT * FROM records ORDER BY id DESC LIMIT 200'))
@app.post('/api/items',status_code=201)
def create_item(d:Record):
    with db() as c:
        cur=c.execute('INSERT INTO records(date,region,product,revenue,units) VALUES(?,?,?,?,?)',(d.date,d.region,d.product,d.revenue,d.units))
        return dict(c.execute('SELECT * FROM records WHERE id=?',(cur.lastrowid,)).fetchone())

import hashlib
setup("""CREATE TABLE IF NOT EXISTS import_receipts(
 digest TEXT PRIMARY KEY, imported INTEGER NOT NULL,
 created_at TEXT DEFAULT CURRENT_TIMESTAMP);""")
CSV_FIELDS={'date','region','product','revenue','units'}

async def parse_import(file:UploadFile):
    content=await file.read(2_000_001)
    if len(content)>2_000_000:raise HTTPException(413,'File too large (2MB limit)')
    try:
        reader=csv.DictReader(io.StringIO(content.decode('utf-8-sig'),newline=''),strict=True)
        if not reader.fieldnames or len(reader.fieldnames)!=len(CSV_FIELDS) or set(reader.fieldnames)!=CSV_FIELDS:
            raise ValueError('CSV must contain five unique expected headers')
        parsed=[]
        for row in reader:
            if len(parsed)>=5000 or None in row or any(v is None for v in row.values()):
                raise ValueError('Record limit or inconsistent field count')
            record=Record(**row)
            if not record.region.strip() or not record.product.strip():
                raise ValueError('Blank region or product')
            parsed.append((record.date,record.region,record.product,record.revenue,record.units))
        if not parsed:raise ValueError('No data records')
    except (ValueError,UnicodeError,KeyError,TypeError,csv.Error):
        raise HTTPException(422,'Invalid CSV: check header, quoting, row count, dates, and values')
    return hashlib.sha256(content).hexdigest(),parsed

@app.post('/api/import/preview')
async def preview_import(file:UploadFile=File(...)):
    digest,parsed=await parse_import(file)
    with db() as con:
        previous=con.execute('SELECT imported FROM import_receipts WHERE digest=?',(digest,)).fetchone()
    return {'sha256':digest,'records':len(parsed),'repeated_records':len(parsed)-len(set(parsed)),
            'previously_imported':previous is not None,'preview_only':True}

@app.post('/api/import')
async def import_csv(file:UploadFile=File(...),expected_sha256:str|None=None):
    digest,parsed=await parse_import(file)
    if expected_sha256 is not None and expected_sha256!=digest:
        raise HTTPException(409,'File differs from the reviewed preview')
    with db() as con:
        con.execute('BEGIN IMMEDIATE')
        previous=con.execute('SELECT imported FROM import_receipts WHERE digest=?',(digest,)).fetchone()
        if previous:return {'imported':0,'previously_imported':previous['imported'],'replayed':True,'sha256':digest}
        con.executemany('INSERT INTO records(date,region,product,revenue,units) VALUES(?,?,?,?,?)',parsed)
        con.execute('INSERT INTO import_receipts(digest,imported) VALUES(?,?)',(digest,len(parsed)))
        return {'imported':len(parsed),'replayed':False,'sha256':digest}

@app.get('/api/summary')
def summary():
    with db() as c:return rows(c.execute('SELECT region AS label,ROUND(SUM(revenue),2) AS value FROM records GROUP BY region ORDER BY value DESC'))


# v0.3: analytics slicing and CSV export
from fastapi.responses import StreamingResponse

@app.get('/api/report')
def report(region: str | None = None, start: str | None = None, end: str | None = None):
    conditions=[]
    params=[]
    if region:
        conditions.append('region=?');params.append(region)
    if start:
        conditions.append('date>=?');params.append(start)
    if end:
        conditions.append('date<=?');params.append(end)
    where=' WHERE '+' AND '.join(conditions) if conditions else ''
    with db() as con:
        group=rows(con.execute("""SELECT product,COUNT(*) AS entries,
          ROUND(SUM(revenue),2) AS revenue,SUM(units) AS units FROM records"""+where+
          ' GROUP BY product ORDER BY revenue DESC',params))
        return {'filters':{'region':region,'start':start,'end':end},'products':group,
                'total_revenue':round(sum(r['revenue'] for r in group),2)}

@app.get('/api/export.csv')
def export_csv():
    import csv, io
    with db() as con:
        records=rows(con.execute('SELECT date,region,product,revenue,units FROM records ORDER BY id'))
    stream=io.StringIO()
    writer=csv.DictWriter(stream,fieldnames=['date','region','product','revenue','units'])
    writer.writeheader()
    for rec in records:
        # Excel/LibreOffice-compatible CSV import should not execute formula-like cells.
        safe={key:("'"+value if isinstance(value,str) and value.lstrip().startswith(('=','+','-','@','\\t','\\r')) else value)
              for key,value in rec.items()}
        writer.writerow(safe)
    return StreamingResponse(iter([stream.getvalue()]),media_type='text/csv',headers={'Content-Disposition':'attachment; filename="insightlab-export.csv"'})


@app.get('/api/trends/monthly')
def monthly_trends():
    with db() as con:
        return rows(con.execute("""SELECT substr(date,1,7) AS month,
           COUNT(*) AS records,ROUND(SUM(revenue),2) AS revenue,SUM(units) AS units
           FROM records WHERE length(date)>=7 GROUP BY substr(date,1,7) ORDER BY month"""))

from security import install_auth
install_auth(app,DB)
# Added after the auth guard so it wraps it: a browser must be able to read 401 and 429 replies.
app.add_middleware(CORSMiddleware, allow_origins=os.getenv("CORS_ORIGINS", "http://localhost:5173").split(","), allow_credentials=True, allow_methods=["*"], allow_headers=["*"])
