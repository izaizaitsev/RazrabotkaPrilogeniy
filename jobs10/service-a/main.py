import json
import logging
import threading
import time
from contextlib import asynccontextmanager
from uuid import uuid4

import pika
from fastapi import FastAPI, HTTPException
from pydantic import BaseModel, Field

logging.basicConfig(level=logging.INFO)
jobs = {}
lock = threading.Lock()
stop = threading.Event()


def connect():
    return pika.BlockingConnection(pika.ConnectionParameters(
        host='rabbitmq', heartbeat=30, blocked_connection_timeout=5,
        socket_timeout=5))


def setup(conn):
    ch = conn.channel()
    for name in ('tasks', 'results'):
        ch.queue_declare(queue=name, durable=True)
    return ch


def receive(ch, method, properties, body):
    try:
        event = json.loads(body)
        if event['type'] != 'JobCompleted':
            raise ValueError('Unexpected event')
        record = {'id': event['id'], 'status': 'DONE',
                  'result': event['result'], 'completedAt': event['completedAt']}
        with lock:
            if jobs.get(event['id'], {}).get('status') != 'DONE':
                jobs[event['id']] = record
        ch.basic_ack(method.delivery_tag)
    except (ValueError, KeyError, TypeError):
        logging.exception('Invalid result')
        ch.basic_nack(method.delivery_tag, requeue=False)


def listen():
    while not stop.is_set():
        conn = None
        try:
            conn = connect()
            ch = setup(conn)
            ch.basic_qos(prefetch_count=1)
            ch.basic_consume('results', receive)
            while not stop.is_set():
                conn.process_data_events(time_limit=1)
        except Exception:
            logging.exception('Result consumer disconnected')
            stop.wait(2)
        finally:
            if conn and conn.is_open:
                conn.close()


@asynccontextmanager
async def lifespan(app):
    stop.clear()
    thread = threading.Thread(target=listen, daemon=True)
    thread.start()
    yield
    stop.set()
    thread.join(timeout=3)


app = FastAPI(title='Async Jobs API', lifespan=lifespan)


class JobRequest(BaseModel):
    text: str = Field(min_length=1, max_length=10000)


@app.post('/jobs', status_code=202)
def create_job(request: JobRequest):
    job_id = str(uuid4())
    accepted = {'id': job_id, 'status': 'ACCEPTED'}
    with lock:
        jobs[job_id] = accepted.copy()
    conn = None
    try:
        conn = connect()
        ch = setup(conn)
        ch.confirm_delivery()
        ch.basic_publish('', 'tasks', json.dumps({'id': job_id, 'text': request.text}),
                         pika.BasicProperties(delivery_mode=2, content_type='application/json', message_id=job_id),
                         mandatory=True)
    except Exception:
        logging.exception('Publish failed')
        raise HTTPException(503, 'Broker unavailable or publication unconfirmed')
    finally:
        if conn and conn.is_open:
            conn.close()
    return accepted


@app.get('/jobs/{job_id}')
def get_job(job_id: str):
    with lock:
        if job_id not in jobs:
            raise HTTPException(404, 'Job not found')
        return jobs[job_id].copy()
