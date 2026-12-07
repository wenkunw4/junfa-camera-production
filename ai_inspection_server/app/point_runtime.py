"""Point-level runtime telemetry, separate from Feishu validity and event state."""
import datetime as dt
from . import db, clock

ERRORS = {'', 'stream_unreachable', 'capture_error', 'ai_error', 'ai_parse_error', 'ai_rate_limit', 'ai_provider_rate_limit', 'ai_local_qpm', 'ai_local_concurrency', 'ai_pending', 'ai_timeout',
          'stream_auth', 'stream_timeout', 'stream_path'}


def ingest(conn, machine, items):
    accepted = 0
    for item in items:
        if item.run_status not in ('online','offline','error','checking') or item.error_code not in ERRORS:
            continue
        if not db.one(conn, 'SELECT record_id FROM ai_inspection_point WHERE record_id=%s AND plot=%s '
                      'AND sub_plot=%s AND is_deleted=0', (item.record_id,machine['plot'],machine['sub_plot'])):
            continue
        now = clock.now()
        try:
            at = clock.from_ms(item.at)
            ai_at = clock.from_ms(item.last_ai_at) if item.last_ai_at else None
            heartbeat = clock.from_ms(item.heartbeat_at) if item.heartbeat_at else None
        except (ValueError, OverflowError, OSError):
            continue
        if at > now + dt.timedelta(minutes=5) or (ai_at and ai_at > at) or (heartbeat and heartbeat > at):
            continue
        # Atomic conditional update prevents delayed/retried reports overwriting newer samples.
        db.insert(conn,'ai_inspection_point_runtime',dict(record_id=item.record_id,
            machine_id=machine['machine_id'],checked_at=at,received_at=now,
            run_status=item.run_status,error_code=item.error_code,last_ai_at=ai_at,heartbeat_at=heartbeat),ignore=True)
        db.execute(conn, 'UPDATE ai_inspection_point_runtime SET machine_id=%s,checked_at=%s,received_at=%s,'
                   'run_status=%s,error_code=%s,last_ai_at=CASE WHEN last_ai_at IS NULL OR last_ai_at<%s '
                   'THEN %s ELSE last_ai_at END,heartbeat_at=CASE WHEN heartbeat_at IS NULL OR heartbeat_at<%s '
                   'THEN %s ELSE heartbeat_at END WHERE record_id=%s AND checked_at<=%s',
                   (machine['machine_id'],at,now,item.run_status,item.error_code,ai_at,ai_at,heartbeat,heartbeat,item.record_id,at))
        accepted += 1
    return {'accepted':accepted}


def read_all(conn):
    try:
        return db.query(conn,'SELECT * FROM ai_inspection_point_runtime'), True
    except Exception as exc:
        # Backwards compatible before the new migration is deployed; never conceal other DB failures.
        if (getattr(exc,'args',()) and exc.args[0] == 1146) or 'no such table: ai_inspection_point_runtime' in str(exc):
            return [], False
        raise
