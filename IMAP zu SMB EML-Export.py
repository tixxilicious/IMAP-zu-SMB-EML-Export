#!/usr/bin/env python3
"""
IMAP zu SMB EML-Export
Exportiert alle E-Mails von IMAP-Server als EML-Dateien in SMB-Freigabe
"""

import imaplib
import logging
import sys
import os
from datetime import datetime
import time
import re
from pathlib import Path
import threading
from queue import Queue
from concurrent.futures import ThreadPoolExecutor

# Konfiguration ZUERST
IMAP_SERVER = "192.168.1.192"
IMAP_PORT = 143
IMAP_USER = "user"
IMAP_PASS = "PW"
USE_STARTTLS = True

# SMB-Freigabe
SMB_PATH = r"\\192.168.1.243\Msft Virtual Disk 600GB\"
SMB_USER = "smbadmin"
SMB_PASS = "smbadmin"

# Optionen
EXPORT_FORMAT = "EML"  # EML, MBOX, etc.
BATCH_SIZE = 100  # Emails pro Batch loggen
NUM_THREADS = 8   # Anzahl der parallelen Export-Threads
DELETE_AFTER_EXPORT = None  # Wird am Start abgefragt (True/False)

# Logging konfigurieren (nach Konfiguration)
log_filename = f'imap_export_{IMAP_USER}.log'
logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s - %(levelname)s - %(message)s',
    handlers=[
        logging.FileHandler(log_filename, encoding='utf-8'),
        logging.StreamHandler(sys.stdout)
    ]
)
logger = logging.getLogger(__name__)


class IMAPExporter:
    def __init__(self):
        self.imap_connection = None
        self.export_path = None
        self.stats = {
            'total_mails': 0,
            'exported': 0,
            'failed': 0,
            'folders': {}
        }
        self.stats_lock = threading.Lock()  # Thread-sicher Stats aktualisieren
    
    def connect_imap(self):
        """Verbindung zum IMAP-Server herstellen"""
        try:
            self.imap_connection = imaplib.IMAP4(IMAP_SERVER, IMAP_PORT)
            logger.info(f"Mit IMAP-Server {IMAP_SERVER}:{IMAP_PORT} verbunden")
            
            if USE_STARTTLS:
                self.imap_connection.starttls()
                logger.info("STARTTLS aktiviert")
            
            self.imap_connection.login(IMAP_USER, IMAP_PASS)
            logger.info(f"Mit Benutzer '{IMAP_USER}' angemeldet")
            return True
                
        except Exception as e:
            logger.error(f"IMAP-Verbindungsfehler: {e}")
            return False
    
    def setup_export_path(self):
        """SMB-Pfad vorbereiten"""
        try:
            # Versuche SMB-Pfad zu mounten (Windows)
            os.system(f'net use "{SMB_PATH}" "{SMB_PASS}" /user:{SMB_USER} /persistent:no')
            
            # Prüfe ob Pfad existiert
            if os.path.exists(SMB_PATH):
                self.export_path = SMB_PATH
                logger.info(f"Export-Pfad: {self.export_path}")
                return True
            else:
                logger.error(f"SMB-Pfad nicht erreichbar: {SMB_PATH}")
                return False
        
        except Exception as e:
            logger.error(f"SMB-Setup Fehler: {e}")
            return False
    
    def sanitize_folder_name(self, folder_name):
        """Ordnernamen für Dateisystem bereinigen"""
        # Ersetze ungültige Zeichen
        invalid_chars = r'[<>:"/\\|?*]'
        safe_name = re.sub(invalid_chars, '_', folder_name)
        # Begrenze Länge
        safe_name = safe_name[:50]
        return safe_name
    
    def sanitize_filename(self, mail_id, subject=""):
        """Dateinamen für E-Mail erstellen"""
        # Verwende Mail-ID als Basis
        if subject:
            # Entferne ungültige Zeichen aus Subject
            subject = re.sub(r'[<>:"/\\|?*]', '_', subject)
            subject = subject[:30]
            filename = f"{mail_id}_{subject}.eml"
        else:
            filename = f"{mail_id}.eml"
        
        return filename
    
    def export_mail(self, mail_data):
        """Exportiert eine einzelne E-Mail (für Threading)"""
        try:
            mailbox_name, mail_id, folder_path = mail_data
            
            # Erstelle neue IMAP-Verbindung für diesen Thread
            imap = imaplib.IMAP4(IMAP_SERVER, IMAP_PORT)
            if USE_STARTTLS:
                imap.starttls()
            imap.login(IMAP_USER, IMAP_PASS)
            
            # Wähle Ordner und hole E-Mail
            status, _ = imap.select(mailbox_name)
            if status != 'OK':
                logger.debug(f"Select-Fehler für {mailbox_name}: {status}")
                imap.close()
                imap.logout()
                return False
            
            status, data = imap.fetch(mail_id, '(RFC822 BODY[HEADER.FIELDS (SUBJECT)])')
            
            if status != 'OK' or not data[0]:
                logger.debug(f"Fetch-Fehler für Mail {mail_id}: status={status}, data={data}")
                imap.close()
                imap.logout()
                return False
            
            message_data = data[0][1]
            
            # Extrahiere Subject
            subject = ""
            try:
                if len(data) > 1 and data[1]:
                    subject_bytes = data[1]
                    subject = subject_bytes.decode('utf-8', errors='ignore')
                    subject = subject.replace('Subject: ', '').strip()[:30]
            except:
                pass
            
            # Speichere EML-Datei (überschreibe wenn vorhanden)
            filename = self.sanitize_filename(mail_id.decode() if isinstance(mail_id, bytes) else mail_id, subject)
            file_path = os.path.join(folder_path, filename)
            
            with open(file_path, 'wb') as f:
                f.write(message_data)
            
            # Wenn DELETE_AFTER_EXPORT aktiv: lösche E-Mail vom IMAP
            if DELETE_AFTER_EXPORT:
                try:
                    imap.store(mail_id, '+FLAGS', '\\Deleted')
                except Exception as e:
                    logger.debug(f"Fehler beim Markieren als gelöscht: {e}")
            
            imap.close()
            imap.logout()
            return True
        
        except Exception as e:
            logger.debug(f"Fehler beim Export von Mail {mail_id}: {str(e)}")
            return False
    
    def export_mailbox(self, mailbox_name):
        """Exportiert alle E-Mails aus einer Mailbox mit Multi-Threading"""
        try:
            logger.info(f"\n=== Exportiere Ordner: {mailbox_name} ===")
            
            # Ordner auswählen
            status, data = self.imap_connection.select(mailbox_name)
            if status != 'OK':
                logger.warning(f"Konnte Ordner '{mailbox_name}' nicht auswählen")
                return 0
            
            # E-Mails abrufen
            status, data = self.imap_connection.search(None, 'ALL')
            if status != 'OK':
                logger.warning(f"Konnte E-Mails in '{mailbox_name}' nicht abrufen")
                return 0
            
            mail_ids = data[0].split() if data[0] else []
            logger.info(f"Ordner '{mailbox_name}': {len(mail_ids)} E-Mails gefunden")
            
            # Erstelle Ordner für diese Mailbox
            safe_folder = self.sanitize_folder_name(mailbox_name)
            folder_path = os.path.join(self.export_path, safe_folder)
            
            try:
                os.makedirs(folder_path, exist_ok=True)
                logger.info(f"Ordner erstellt: {folder_path}")
            except Exception as e:
                logger.error(f"Konnte Ordner nicht erstellen: {e}")
                return 0
            
            # Vorbereitung für Multi-Threading
            mail_tasks = [(mailbox_name, mail_id, folder_path) for mail_id in mail_ids]
            exported = 0
            failed = 0
            
            # Verwende ThreadPoolExecutor für parallele Exports
            with ThreadPoolExecutor(max_workers=NUM_THREADS) as executor:
                results = list(executor.map(self.export_mail, mail_tasks))
            
            # Zähle Erfolge/Fehler
            exported = sum(1 for r in results if r)
            failed = sum(1 for r in results if not r)
            
            # Log Fortschritt
            logger.info(f"Ordner '{mailbox_name}' fertig: {exported} erfolgreich, {failed} Fehler")
            
            with self.stats_lock:
                self.stats['folders'][mailbox_name] = {'exported': exported, 'failed': failed}
            
            return exported
        
        except Exception as e:
            logger.error(f"Fehler beim Exportieren von '{mailbox_name}': {e}")
            return 0
    
    def export_all(self):
        """Exportiert alle Mailboxen"""
        global DELETE_AFTER_EXPORT
        
        try:
            # Frage am Anfang nach Delete-Option
            logger.info(f"\n{'='*60}")
            logger.info("IMAP zu EML Export - Delete-Option")
            logger.info(f"{'='*60}")
            
            while True:
                user_input = input("Sollen E-Mails nach erfolgreichen Export vom IMAP gelöscht werden? (ja/nein): ").strip().lower()
                if user_input in ['ja', 'j', 'yes', 'y']:
                    DELETE_AFTER_EXPORT = True
                    logger.info("DELETE-MODUS AKTIV: E-Mails werden nach Export gelöscht!")
                    break
                elif user_input in ['nein', 'n', 'no']:
                    DELETE_AFTER_EXPORT = False
                    logger.info("E-Mails werden NICHT gelöscht (nur kopiert)")
                    break
                else:
                    print("Ungültige Eingabe. Bitte 'ja' oder 'nein' eingeben.")
            
            logger.info(f"\n{'='*60}\n")
            
            if not self.connect_imap():
                return False
            
            if not self.setup_export_path():
                return False
            
            logger.info(f"\n{'='*60}")
            logger.info(f"Starte IMAP zu EML Export")
            logger.info(f"Ziel: {self.export_path}")
            logger.info(f"{'='*60}\n")
            
            start_time = time.time()
            
            # Hole alle Mailboxen
            status, mailboxes = self.imap_connection.list()
            if status != 'OK':
                logger.error("Konnte Mailboxen nicht auflisten")
                return False
            
            mailbox_list = []
            
            # Parse Mailboxen
            for mailbox in mailboxes:
                try:
                    mailbox_str = mailbox.decode('utf-8', errors='ignore') if isinstance(mailbox, bytes) else str(mailbox)
                    
                    # Ignoriere \Noselect Ordner
                    if '\\Noselect' in mailbox_str or '\\NoInferiors' in mailbox_str:
                        continue
                    
                    # Parse Ordnernamen
                    mailbox_name = None
                    
                    if mailbox_str.startswith('('):
                        close_paren = mailbox_str.find(')')
                        if close_paren != -1:
                            rest = mailbox_str[close_paren+1:].strip()
                            
                            if rest.startswith('"'):
                                quote_end = rest.find('"', 1)
                                if quote_end != -1:
                                    rest = rest[quote_end+1:].strip()
                            else:
                                space_pos = rest.find(' ')
                                if space_pos != -1:
                                    rest = rest[space_pos+1:].strip()
                            
                            if rest.startswith('"'):
                                quote_end = rest.find('"', 1)
                                if quote_end != -1:
                                    mailbox_name = rest[1:quote_end]
                            else:
                                mailbox_name = rest.split()[0] if rest else None
                    
                    if mailbox_name and mailbox_name != 'NIL':
                        mailbox_list.append(mailbox_name)
                
                except Exception as e:
                    logger.debug(f"Fehler beim Parsen von Mailbox: {e}")
                    continue
            
            logger.info(f"Gefunden: {len(mailbox_list)} Mailboxen")
            logger.info(f"Mailboxen: {mailbox_list}\n")
            
            # Exportiere jede Mailbox
            for mailbox_name in mailbox_list:
                try:
                    exported = self.export_mailbox(mailbox_name)
                    with self.stats_lock:
                        self.stats['exported'] += exported
                    
                    # Nach Export: EXPUNGE wenn Delete-Mode aktiv
                    if DELETE_AFTER_EXPORT and exported > 0:
                        try:
                            status, _ = self.imap_connection.select(mailbox_name)
                            if status == 'OK':
                                self.imap_connection.expunge()
                                logger.info(f"Ordner '{mailbox_name}' nach EXPUNGE bereinigt")
                        except Exception as e:
                            logger.warning(f"EXPUNGE-Fehler in '{mailbox_name}': {e}")
                
                except Exception as e:
                    logger.error(f"Fehler beim Exportieren von '{mailbox_name}': {e}")
                    with self.stats_lock:
                        self.stats['failed'] += 1
            
            elapsed = time.time() - start_time
            
            # Zusammenfassung
            logger.info(f"\n{'='*60}")
            logger.info(f"EXPORT FERTIG")
            logger.info(f"{'='*60}")
            logger.info(f"Gesamt exportiert: {self.stats['exported']} E-Mails")
            logger.info(f"Fehler: {self.stats['failed']}")
            logger.info(f"Dauer: {elapsed:.1f} Sekunden")
            logger.info(f"Ziel: {self.export_path}")
            logger.info(f"Ordner: {len(self.stats['folders'])}")
            if DELETE_AFTER_EXPORT:
                logger.info(f"DELETE-MODUS: E-Mails wurden vom IMAP gelöscht")
            else:
                logger.info(f"COPY-MODUS: E-Mails verbleiben auf dem IMAP-Server")
            logger.info(f"{'='*60}")
            
            # Detaillierte Ordner-Zusammenfassung
            logger.info(f"\nDETAILLIERTE ZUSAMMENFASSUNG PRO ORDNER:")
            logger.info(f"{'-'*60}")
            total_exported = 0
            total_failed = 0
            for folder_name, stats in sorted(self.stats['folders'].items()):
                exported = stats['exported']
                failed = stats['failed']
                total = exported + failed
                total_exported += exported
                total_failed += failed
                logger.info(f"{folder_name:40} | {exported:5} ok | {failed:5} fehler | Total: {total:5}")
            
            logger.info(f"{'-'*60}")
            logger.info(f"{'GESAMT':40} | {total_exported:5} ok | {total_failed:5} fehler | Total: {total_exported + total_failed:5}")
            logger.info(f"{'='*60}\n")
            
            return True
        
        except Exception as e:
            logger.error(f"Export-Fehler: {e}")
            import traceback
            logger.error(traceback.format_exc())
            return False
        
        finally:
            if self.imap_connection:
                try:
                    self.imap_connection.close()
                except:
                    pass


if __name__ == "__main__":
    exporter = IMAPExporter()
    success = exporter.export_all()
    
    # Fenster offenhalten für finale Anzeige
    input("\nDrücke Enter zum Schliessen...")
    sys.exit(0 if success else 1)
