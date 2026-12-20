"""Destructively reseed LedgerLens demo data. Never run against production."""
import os
import random
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from decimal import Decimal

import psycopg
from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parents[1]
load_dotenv(ROOT / '.env')
DAY = timedelta(days=1)


def month(d, offset):
    n = d.year * 12 + d.month - 1 + offset
    return date(n // 12, n % 12 + 1, 1)


def timestamp(d, hour=12):
    return datetime(d.year, d.month, d.day, hour, tzinfo=timezone.utc)


def generate(today):
    rng = random.Random(42)
    start = month(today, -6)
    # Rolling six calendar months, clamping the day for shorter months.
    start = start.replace(day=min(today.day, (month(start, 1)-DAY).day))
    days = (today-start).days + 1
    last = month(today, -1)
    duplicate_day = last.replace(day=15)
    failure_day = last.replace(day=5)
    gpu_day = today - 21*DAY
    churn_day = today - 45*DAY
    regions = ['us-east-1', 'us-west-2', 'eu-west', 'ap-south-1']
    plans = ['Starter', 'Pro', 'Enterprise']
    prices = {'Starter': 4900, 'Pro': 19900, 'Enterprise': 149900}
    customers, subscriptions, invoices, usage, deployments = [], [], [], [], []
    # Stable cohorts guarantee sufficient customers for controlled comparisons.
    for i in range(1, 1001):
        plan = plans[0 if i <= 400 else 1 if i <= 800 else 2]
        region = 'eu-west' if 801 <= i <= 900 else rng.choice(regions)
        joined = start if i <= 900 else start + rng.randrange(max(1, days-65))*DAY
        segment = {'Starter':'startup','Pro':'mid_market','Enterprise':'enterprise'}[plan]
        name = f"{rng.choice(['Atlas','Nova','Vertex','Cedar','Orbit','Summit'])} {rng.choice(['Labs','Systems','Cloud','Digital','Works'])} {i:04d}"
        customers.append((name, segment, region, rng.choice(['Aisha','Daniel','Priya','Marco','Sara']), timestamp(joined,0)))
        # 5 versus 20 cancellations in equal seven-day windows; no background churn in this cohort.
        canceled = (churn_day - (1+(i-801)%7)*DAY if 801 <= i <= 805 else
                    churn_day + (i-806)%7*DAY if 806 <= i <= 825 else None)
        if canceled is None and not (plan == 'Enterprise' and region == 'eu-west') and i > 900 and rng.random() < .08:
            canceled = today - rng.randrange(1,30)*DAY
        subscriptions.append((i, plan, 'canceled' if canceled else 'active', prices[plan], rng.randint(2,10) if plan=='Starter' else rng.randint(15,80) if plan=='Pro' else rng.randint(100,500), joined, canceled))

    def invoice(i, issued, status, suffix=''):
        amount = subscriptions[i-1][3]
        paid = issued if status == 'paid' else None
        invoices.append((i,i,f'INV-{i:04d}-{issued:%Y%m%d}{suffix}',amount,status,issued,issued+14*DAY,paid))

    for i, plan, _, _, _, joined, canceled in subscriptions:
        for offset in range(-6,1):
            issued = month(today, offset).replace(day=5 if plan=='Starter' else 15)
            if not joined <= issued <= today or (canceled and issued >= canceled):
                continue
            # Same 400 Starter customers: 20 failures normally, 160 on target cycle.
            if plan == 'Starter':
                failed = i <= (160 if issued == failure_day else 20)
                status = 'uncollectible' if failed and issued+14*DAY <= today else 'open' if failed else 'paid'
            else:
                status = 'paid' if 401 <= i <= 440 or rng.random() < .96 else 'open'
            invoice(i,issued,status)
            # Unique invoice numbers, identical economic obligation.
            if 401 <= i <= 440 and issued == duplicate_day:
                invoice(i,issued,'paid','-DUP')

    for k in range(days):
        d = start+k*DAY
        # Fixed GPU baseline $100/day; release adds $600/day for seven days.
        gpu_cost = 10000 + (60000 if gpu_day <= d < gpu_day+7*DAY else 0)
        usage.append((401,d,'ml-inference','us-east-1',Decimal(gpu_cost)/100,gpu_cost))
        # Weekend staging spend $600/day versus $100 on weekdays.
        staging_cost = 60000 if d.weekday() >= 5 else 10000
        usage.append((402,d,'staging-analytics','us-east-1',Decimal(staging_cost)/100,staging_cost))
        eligible = [i for i in range(1,1001) if subscriptions[i-1][5] <= d and (subscriptions[i-1][6] is None or d < subscriptions[i-1][6])]
        for i in rng.sample(eligible, 215):
            service = rng.choice(['object-storage','managed-postgres','compute','cdn','queue','cache'])
            units = rng.randint(10,20000)
            usage.append((i,d,service,customers[i-1][2],Decimal(units)/100,rng.randint(50,18000)))
        for j in range(16):
            service = rng.choice(['web-app','worker','billing-api','search-api','notifications','staging-analytics'])
            if service == 'staging-analytics' and d.weekday() >= 5:
                service = 'worker'
            deployments.append((rng.choice(eligible),service,'staging' if service=='staging-analytics' else rng.choice(['staging','production']),f'v{rng.randint(1,8)}.{rng.randint(0,30)}',rng.choices(['succeeded','failed','rolled_back'],[94,4,2])[0],rng.choice(['ci-bot','platform-team','release-bot']),timestamp(d,j),rng.randint(30,900)))
    deployments.extend([(None,'ml-inference','production','v2.14','succeeded','release-bot',timestamp(gpu_day,0),180),(None,'payments-api','production','v3.8','succeeded','release-bot',timestamp(churn_day,0),240)])
    return (customers,subscriptions,invoices,usage,deployments), (gpu_day,duplicate_day,churn_day,failure_day,start,today)


TABLES = {
    'customers':'company_name,segment,region,account_owner,created_at',
    'subscriptions':'customer_id,plan_name,status,mrr_cents,seats,started_at,canceled_at',
    'invoices':'subscription_id,customer_id,invoice_number,amount_cents,status,issued_at,due_at,paid_at',
    'cloud_usage_daily':'customer_id,usage_date,service_name,region,usage_units,cost_cents',
    'deployments':'customer_id,service_name,environment,version,status,deployed_by,deployed_at,duration_seconds',
}


def verify(cur, dates):
    gpu, dup, churn, fail, start, today = dates
    def query(sql, params=()):
        cur.execute(sql,params)
        return cur.fetchone()
    def money(cents):
        return f'${cents/100:,.2f}'
    def gpu_window(d):
        return query("SELECT count(*),sum(cost_cents) FROM analytics.cloud_usage_daily WHERE service_name='ml-inference' AND region='us-east-1' AND usage_date >= %s AND usage_date < %s",(d,d+7*DAY))
    _, baseline = gpu_window(gpu-7*DAY)
    n, spike = gpu_window(gpu)
    assert n == 7 and spike-baseline == 420000
    n, extra = query("""SELECT count(*),sum(amount_cents*(n-1)) FROM (SELECT i.customer_id,i.subscription_id,i.amount_cents,count(*) n FROM analytics.invoices i JOIN analytics.subscriptions s USING(subscription_id) WHERE s.plan_name='Pro' AND i.status='paid' AND i.issued_at=%s GROUP BY i.customer_id,i.subscription_id,i.amount_cents HAVING count(*)>1) x""",(dup,))
    assert n == 40 and extra == 796000
    def churn_window(d):
        return query("SELECT count(*),sum(s.mrr_cents) FROM analytics.subscriptions s JOIN analytics.customers c USING(customer_id) WHERE c.region='eu-west' AND s.plan_name='Enterprise' AND s.canceled_at >= %s AND s.canceled_at < %s",(d,d+7*DAY))
    before, old_mrr = churn_window(churn-7*DAY)
    after, lost_mrr = churn_window(churn)
    assert before == 5 and after == 20
    weekends, waste = query("SELECT count(*),sum(cost_cents) FROM analytics.cloud_usage_daily WHERE service_name='staging-analytics' AND extract(isodow from usage_date)>=6")
    zero, = query("SELECT count(*) FROM analytics.deployments WHERE service_name='staging-analytics' AND extract(isodow from deployed_at AT TIME ZONE 'UTC')>=6")
    assert zero == 0 and waste == weekends*60000
    def failures(d):
        return query("SELECT count(*),count(*) FILTER(WHERE i.status='uncollectible'),coalesce(sum(i.amount_cents) FILTER(WHERE i.status='uncollectible'),0) FROM analytics.invoices i JOIN analytics.subscriptions s USING(subscription_id) WHERE s.plan_name='Starter' AND i.issued_at=%s",(d,))
    total0, failed0, _ = failures(month(fail,-1).replace(day=5))
    total, failed, unpaid = failures(fail)
    assert (total0,failed0,total,failed)==(400,20,400,160)
    return [
        ('GPU spike',f'{gpu} to {gpu+6*DAY}', '7 days',money(spike-baseline)+' excess'),
        ('Duplicate paid invoices',str(dup),'40 extra',money(extra)+' overbilled'),
        ('Enterprise churn',f'{churn} to {churn+6*DAY}',f'{before} -> {after}',money(lost_mrr)+' lost MRR'),
        ('Weekend staging',f'{start} to {today}',f'{weekends} days / 0 deploys',money(waste)+' spend'),
        ('Starter failures',str(fail),f'{failed0}/{total0} -> {failed}/{total}',money(unpaid)+' unpaid'),
    ]


def main():
    url = os.environ.get('DATABASE_URL_ADMIN')
    if not url:
        raise SystemExit('DATABASE_URL_ADMIN is missing from .env')
    today = date.fromisoformat(os.environ.get('SEED_AS_OF',datetime.now(timezone.utc).date().isoformat()))
    rows, dates = generate(today)
    # COPY and verification share one transaction: any failure rolls back the truncate too.
    with psycopg.connect(url) as conn, conn.cursor() as cur:
        cur.execute('TRUNCATE '+', '.join('analytics.'+t for t in TABLES)+' RESTART IDENTITY CASCADE')
        for (table, columns), batch in zip(TABLES.items(),rows):
            with cur.copy(f'COPY analytics.{table} ({columns}) FROM STDIN') as copy:
                for row in batch:
                    copy.write_row(row)
        summary = verify(cur,dates)
    print(f'Seeded {sum(map(len,rows)):,} rows (as of {today})')
    for table,batch in zip(TABLES,rows):
        print(f'  {table:24} {len(batch):>7,}')
    print(f"\n{'Anomaly':26} {'Date / window':26} {'Count':25} Amount")
    print('-'*105)
    for name,window,count,amount in summary:
        print(f'{name:26} {window:26} {count:25} {amount}')


if __name__ == '__main__':
    main()
