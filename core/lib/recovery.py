"""Bounded configuration publication. This never restores packages or databases."""
import errno
import fcntl
import hashlib
import json
import os
from pathlib import Path
import shutil
import stat
import tempfile

from backup import artifact_record, sync_directory


def require_lock(lock):
    lock.child_options()
    fcntl.flock(lock.fd, fcntl.LOCK_EX | fcntl.LOCK_NB)


def signature(path):
    path = Path(path)
    if not os.path.lexists(path):
        return None
    metadata = path.lstat()
    if not stat.S_ISREG(metadata.st_mode):
        raise ValueError('Managed configuration target must be a regular file')
    attributes = {name: os.getxattr(path, name).hex() for name in sorted(os.listxattr(path))}
    return {'sha256': artifact_record(path.parent, path, 'configuration')['sha256'],
            'xattrs_sha256': hashlib.sha256(json.dumps(attributes, sort_keys=True).encode()).hexdigest(),
            'mode': stat.S_IMODE(metadata.st_mode), 'uid': metadata.st_uid, 'gid': metadata.st_gid,
            'mtime_ns': metadata.st_mtime_ns, 'ctime_ns': metadata.st_ctime_ns,
            'device': metadata.st_dev, 'inode': metadata.st_ino}


def content_metadata(value):
    return {name: value[name] for name in ('sha256', 'xattrs_sha256', 'mode', 'uid', 'gid')}


class ConfigTransaction:
    """Stage text files privately, then publish only validated candidates.

    Caller supplies native validation/service checks and retains actual maintenance
    ownership. Original and candidate artifacts survive recovery for diagnosis.
    """
    def __init__(self, directory, lock):
        require_lock(lock)
        self.directory = Path(directory).resolve()
        self.directory.mkdir(mode=0o700, parents=True, exist_ok=False)
        self.lock = lock
        self.record = {'schema_version': 1, 'kind': 'configuration', 'phase': 'staging',
                       'files': [], 'new_directories': []}
        self._write_record()

    @classmethod
    def load(cls, directory, lock):
        require_lock(lock)
        transaction = cls.__new__(cls)
        transaction.directory = Path(directory).resolve()
        transaction.lock = lock
        metadata = transaction.directory.lstat()
        if not stat.S_ISDIR(metadata.st_mode) or metadata.st_uid != os.geteuid() or stat.S_IMODE(metadata.st_mode) & 0o077:
            raise ValueError('Operation directory must be private and owned by the recovery user')
        record_path = transaction.directory / 'operation.json'
        metadata = record_path.lstat()
        if not stat.S_ISREG(metadata.st_mode) or metadata.st_uid != os.geteuid() or stat.S_IMODE(metadata.st_mode) & 0o077:
            raise ValueError('Operation record must be a private regular file owned by the recovery user')
        transaction.record = json.loads(record_path.read_text())
        if transaction.record.get('schema_version') != 1 or transaction.record.get('kind') != 'configuration':
            raise ValueError('Unsupported configuration operation record')
        for index, entry in enumerate(transaction.record['files']):
            path = Path(entry['path'])
            if entry['index'] != index or not path.is_absolute() or path.resolve() != path or path.is_relative_to(transaction.directory):
                raise ValueError('Invalid managed configuration path or artifact index')
        return transaction

    def _write_record(self):
        require_lock(self.lock)
        candidate = self.directory / 'operation.pending'
        with open(candidate, 'w') as stream:
            os.chmod(candidate, 0o600)
            json.dump(self.record, stream, indent=2)
            stream.write('\n')
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(candidate, self.directory / 'operation.json')
        sync_directory(self.directory)

    def stage(self, path, content, mode=None, owner=None):
        require_lock(self.lock)
        if self.record['phase'] not in ('staging', 'validated', 'validation_failed'):
            raise RuntimeError('Cannot stage files after publication starts')
        path = Path(path).resolve()
        if path.is_relative_to(self.directory):
            raise ValueError('Configuration target cannot be inside its operation directory')
        entry = next((item for item in self.record['files'] if item['path'] == str(path)), None)
        if entry is None:
            before = signature(path)
            if before is not None and path.stat().st_nlink != 1:
                raise ValueError('Hard-linked configuration requires explicit operator reconciliation')
            index = len(self.record['files'])
            entry = {'path': str(path), 'index': index, 'before': before, 'publish_attempted': False}
            if before is not None:
                original = self.directory / f'{index}.before'
                shutil.copy2(path, original)
                if signature(path) != before or signature(original)['sha256'] != before['sha256']:
                    raise RuntimeError('Configuration changed while capturing its prior state')
                with open(original, 'rb') as stream:
                    os.fsync(stream.fileno())
            self.record['files'].append(entry)
        candidate = self.directory / f'{entry["index"]}.candidate'
        if entry['before'] is not None:
            shutil.copy2(self.directory / f'{entry["index"]}.before', candidate)
        with open(candidate, 'w', encoding='utf-8') as stream:
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        candidate.chmod(mode if mode is not None else (entry['before']['mode'] if entry['before'] else 0o644))
        with open(candidate, 'rb') as stream:
            os.fsync(stream.fileno())
        entry['owner'] = list(owner) if owner is not None else ([entry['before']['uid'], entry['before']['gid']]
                                                              if entry['before'] else [os.geteuid(), os.getegid()])
        entry['candidate'] = signature(candidate)
        self.record['phase'] = 'staging'
        self._write_record()

    def validate(self, validator):
        require_lock(self.lock)
        if self.record['phase'] not in ('staging', 'validated', 'validation_failed'):
            raise RuntimeError('Cannot validate after publication starts')
        candidates = {item['path']: str(self.directory / f'{item["index"]}.candidate')
                      for item in self.record['files']}
        try:
            if validator(candidates) is not True:
                raise RuntimeError('Candidate configuration validation failed')
            self.record['phase'] = 'validated'
        except Exception:
            self.record['phase'] = 'validation_failed'
            self._write_record()
            raise
        self._write_record()

    def _replace(self, source, target, owner):
        descriptor, temporary = tempfile.mkstemp(prefix='.ls-config-', dir=target.parent)
        os.close(descriptor)
        try:
            os.chown(temporary, *owner)
            shutil.copy2(source, temporary)
            for name in set(os.listxattr(temporary)) - set(os.listxattr(source)):
                os.removexattr(temporary, name)
            with open(temporary, 'rb') as stream:
                os.fsync(stream.fileno())
            os.replace(temporary, target)
            sync_directory(target.parent)
        finally:
            Path(temporary).unlink(missing_ok=True)

    def publish(self):
        require_lock(self.lock)
        if self.record['phase'] != 'validated':
            raise RuntimeError('Configuration candidates must validate before publication')
        try:
            for entry in self.record['files']:
                target = Path(entry['path'])
                candidate = self.directory / f'{entry["index"]}.candidate'
                if signature(target) != entry['before'] or signature(candidate) != entry['candidate']:
                    raise RuntimeError('Configuration or candidate changed after validation')
                missing = []
                parent = target.parent
                while not parent.exists():
                    missing.append(str(parent))
                    parent = parent.parent
                entry['publish_attempted'] = True
                self.record['phase'] = 'publishing'
                self._write_record()
                for name in reversed(missing):
                    directory = Path(name)
                    try:
                        directory.mkdir(mode=0o755)
                    except FileExistsError:
                        if not directory.is_dir():
                            raise
                    else:
                        metadata = directory.stat()
                        self.record['new_directories'].append({'path': name, 'device': metadata.st_dev, 'inode': metadata.st_ino})
                        self._write_record()
                self._replace(candidate, target, entry['owner'])
                expected = dict(entry['candidate'], uid=entry['owner'][0], gid=entry['owner'][1])
                if content_metadata(signature(target)) != content_metadata(expected):
                    raise RuntimeError('Published configuration bytes/metadata mismatch')
            self.record['phase'] = 'published'
            self._write_record()
        except Exception:
            self.record['phase'] = 'publication_failed'
            self._write_record()
            raise

    def rollback(self, validate_restored, check_services):
        require_lock(self.lock)
        paths = [entry['path'] for entry in self.record['files'] if entry['publish_attempted']]
        try:
            self.record['phase'] = 'restoring_configuration'
            self._write_record()
            for entry in reversed(self.record['files']):
                if not entry['publish_attempted']:
                    continue
                target = Path(entry['path'])
                current = signature(target)
                if current is not None:
                    expected = dict(entry['candidate'], uid=entry['owner'][0], gid=entry['owner'][1])
                    known = [content_metadata(expected)]
                    if entry['before'] is not None:
                        known.append(content_metadata(entry['before']))
                    if content_metadata(current) not in known:
                        raise RuntimeError('Operator configuration changed; automatic recovery refused')
                elif entry['before'] is not None:
                    raise RuntimeError('Managed configuration disappeared; automatic recovery refused')
                if entry['before'] is None:
                    target.unlink(missing_ok=True)
                    if target.parent.exists():
                        sync_directory(target.parent)
                else:
                    original = self.directory / f'{entry["index"]}.before'
                    captured = signature(original)
                    if captured is None or any(captured[key] != entry['before'][key]
                                               for key in ('sha256', 'xattrs_sha256', 'mode', 'mtime_ns')):
                        raise RuntimeError('Prior configuration artifact checksum mismatch')
                    self._replace(original, target, [entry['before']['uid'], entry['before']['gid']])
                    if content_metadata(signature(target)) != content_metadata(entry['before']):
                        raise RuntimeError('Restored configuration bytes/metadata mismatch')
            for entry in reversed(self.record['new_directories']):
                directory = Path(entry['path'])
                try:
                    metadata = directory.lstat()
                    if (metadata.st_dev, metadata.st_ino) != (entry['device'], entry['inode']):
                        continue
                    directory.rmdir()
                    sync_directory(directory.parent)
                except OSError as error:
                    if error.errno not in (errno.ENOTEMPTY, errno.EEXIST, errno.ENOENT):
                        raise
            if validate_restored(paths) is not True or check_services(paths) is not True:
                raise RuntimeError('Restored configuration or affected services failed verification')
            self.record['phase'] = 'configuration_restored'
            self.record.pop('error_type', None)
            self._write_record()
            return True
        except Exception as error:
            self.record['phase'] = 'recovery_required'
            self.record['error_type'] = type(error).__name__
            self._write_record()
            return False
