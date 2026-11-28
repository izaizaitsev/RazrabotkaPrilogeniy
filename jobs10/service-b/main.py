import json
import logging
import time
from datetime import datetime, timezone
import pika

logging.basicConfig(level=logging.INFO)
completed = {}


def handle(ch, method, properties, body):
    try:
        task = json.loads(body)
        job_id, text = task['id'], task['text']
        if not isinstance(job_id, str) or not isinstance(text, str):
            raise ValueError('Invalid task')
    except (ValueError, KeyError, TypeError):
        logging.exception('Invalid task')
        ch.basic_nack(method.delivery_tag, requeue=False)
        return
    if job_id not in completed:
        logging.info('Processing %s', job_id)
        time.sleep(2.5)
        completed[job_id] = {'type': 'JobCompleted', 'id': job_id,
                             'result': {'words': len(text.split()), 'characters': len(text)},
                             'completedAt': datetime.now(timezone.utc).isoformat()}
    else:
        logging.info('Duplicate %s: reusing result', job_id)
    # Acknowledge the task only after the broker confirms the result.
    ch.basic_publish('', 'results', json.dumps(completed[job_id]),
                     pika.BasicProperties(delivery_mode=2, content_type='application/json', message_id=job_id),
                     mandatory=True)
    ch.basic_ack(method.delivery_tag)
    logging.info('Completed %s', job_id)


while True:
    conn = None
    try:
        conn = pika.BlockingConnection(pika.ConnectionParameters(
            host='rabbitmq', heartbeat=30, blocked_connection_timeout=5))
        ch = conn.channel()
        for name in ('tasks', 'results'):
            ch.queue_declare(queue=name, durable=True)
        ch.confirm_delivery()
        ch.basic_qos(prefetch_count=1)
        ch.basic_consume('tasks', handle, auto_ack=False)
        logging.info('Waiting for tasks')
        ch.start_consuming()
    except Exception:
        logging.exception('Worker disconnected; retrying')
        time.sleep(2)
    finally:
        if conn and conn.is_open:
            conn.close()
