"""Offline SQLite backup/restore-copy and administrator recovery.

Never restores over a live database. Run with the same DATABASE_URL as the service.
"""
import argparse
import getpass
from contextlib import closing
import hashlib
import json
import os
from pathlib import Path
import sqlite3
from datetime import datetime,timezone
from sqlalchemy.engine import make_url


def inspect_copy(path):
    path=Path(path).resolve()
    if not path.is_file():raise ValueError('No existe el archivo indicado')
    with closing(sqlite3.connect(path.as_uri()+'?mode=ro',uri=True)) as db:
        if db.execute('PRAGMA integrity_check').fetchone()[0]!='ok':raise ValueError('La copia no supera la comprobación de integridad')
        tables=[r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name")]
        if not {'users','leads','courses','sales'}.issubset(tables):raise ValueError('El archivo no contiene una base del CRM')
        counts={t:db.execute('SELECT count(*) FROM "'+t.replace('"','""')+'"').fetchone()[0] for t in tables}
    with path.open('rb') as file:digest=hashlib.file_digest(file,'sha256').hexdigest()
    return {'sha256':digest,'counts':counts}


def snapshot(source,destination):
    source=Path(source).resolve();destination=Path(destination).resolve()
    if not source.is_file():raise ValueError('No existe la base de origen')
    if source==destination:raise ValueError('La copia debe usar otro archivo')
    destination.parent.mkdir(parents=True,exist_ok=True)
    # Exclusive creation prevents accidental replacement of another database.
    fd=os.open(destination,os.O_CREAT|os.O_EXCL|os.O_WRONLY,0o600);os.close(fd)
    try:
        with closing(sqlite3.connect(source.as_uri()+'?mode=ro',uri=True)) as src:
            with closing(sqlite3.connect(destination)) as dst:src.backup(dst)
        return inspect_copy(destination)
    except Exception:
        destination.unlink(missing_ok=True)
        raise


def configured_database():
    from .config import settings
    url=make_url(settings.database_url)
    if url.get_backend_name()!='sqlite' or not url.database or url.database==':memory:':
        raise ValueError('Esta herramienta requiere SQLite en archivo. Para PostgreSQL usar sus herramientas de respaldo.')
    return Path(url.database).resolve()


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    sub=parser.add_subparsers(dest='action',required=True)
    p=sub.add_parser('backup');p.add_argument('--output',required=True)
    p=sub.add_parser('verify');p.add_argument('file')
    p=sub.add_parser('restore-copy');p.add_argument('file');p.add_argument('--output',required=True)
    p=sub.add_parser('reset-password');p.add_argument('--email',required=True)
    args=parser.parse_args()
    try:
        if args.action=='backup':
            receipt=Path(str(args.output)+'.json')
            if receipt.exists():raise ValueError('Ya existe el comprobante de esa copia; usar otro nombre')
            report=snapshot(configured_database(),args.output)
            report['created_at']=datetime.now(timezone.utc).isoformat()
            # No passwords or tokens are included in this receipt.
            receipt=Path(str(args.output)+'.json')
            fd=os.open(receipt,os.O_CREAT|os.O_EXCL|os.O_WRONLY,0o600)
            with os.fdopen(fd,'w') as f:json.dump(report,f,indent=2)
            print('Copia verificada:',args.output);print(json.dumps(report['counts'],indent=2))
        elif args.action=='verify':
            report=inspect_copy(args.file)
            receipt=Path(str(args.file)+'.json')
            if receipt.exists():
                original=json.loads(receipt.read_text())
                if report['sha256']!=original['sha256'] or report['counts']!=original['counts']:
                    raise ValueError('La copia no coincide con su comprobante original')
            print('Integridad correcta.');print(json.dumps(report,indent=2))
        elif args.action=='restore-copy':
            report=inspect_copy(args.file)
            receipt=Path(str(args.file)+'.json')
            if receipt.exists() and report['sha256']!=json.loads(receipt.read_text())['sha256']:raise ValueError('La copia no coincide con su comprobante')
            if Path(args.output).resolve()==configured_database():raise ValueError('No se restaura sobre la base configurada; usar un archivo separado')
            report=snapshot(args.file,args.output)
            print('Restauración en archivo separado verificada. No se modificó la base activa.')
            print(json.dumps(report['counts'],indent=2))
        else:
            from sqlalchemy import select
            from .database import SessionLocal
            from .models import User,UserSessionVersion,SecurityAudit
            from .operations import revoke_sessions
            from .security import hash_password
            from .database import engine
            # Add only the operational tables required for recovery of a legacy install.
            UserSessionVersion.__table__.create(engine,checkfirst=True)
            SecurityAudit.__table__.create(engine,checkfirst=True)
            with SessionLocal() as db:
                user=db.scalar(select(User).where(User.email==args.email.strip()))
                if not user:raise ValueError('Usuario inexistente')
                password=getpass.getpass('Nueva contraseña (mínimo 12 caracteres): ')
                if len(password)<12 or len(password)>1024 or not password.strip():raise ValueError('Usar entre 12 y 1024 caracteres')
                if password!=getpass.getpass('Repetir contraseña: '):raise ValueError('Las contraseñas no coinciden')
                user.password_hash=hash_password(password)
                revoke_sessions(db,user.id,None,'password_reset_from_console');db.commit()
                print('Contraseña actualizada y sesiones anteriores revocadas. No cambia el estado activo del usuario.')
    except (ValueError,FileExistsError,sqlite3.DatabaseError) as exc:
        parser.exit(1,str(exc)+'\n')

if __name__=='__main__':main()
