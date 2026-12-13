"""Immutable workspace-scoped task contracts. No executable state crosses this boundary."""
import contextlib
import os
import stat
from pathlib import Path

from honey import local, paths, tasks
from honey.hashing import sha256
from honey.rsi import store
from honey.scope import from_task, validate

MAX_BYTES = 512 * 1024  # 20 paths of 4096 UTF-8 characters plus bounded scope fields


def _canonical(cwd):
    return os.path.normcase(os.path.realpath(cwd))


@contextlib.contextmanager
def _directory(workspace_key, create, *, bucket='checkpoints'):
    """Pin each POSIX directory before descending. Reject reparse points on Windows."""
    if bucket not in ('checkpoints', 'workflows'):
        raise ValueError('invalid workspace storage bucket')
    root = os.path.abspath(paths.home())
    if create:
        os.makedirs(os.path.dirname(root), exist_ok=True)
    with contextlib.ExitStack() as stack:
        fd = None
        path = ''
        for component in (root, 'state', bucket, workspace_key):
            path = os.path.join(path, component)
            entry = component if fd is not None else path
            if create:
                try:
                    os.mkdir(entry, mode=0o700, dir_fd=fd)
                except FileExistsError:
                    pass
            info = os.stat(entry, dir_fd=fd, follow_symlinks=False)
            if local.linked(info) or not stat.S_ISDIR(info.st_mode):
                raise ValueError('unsafe checkpoint directory')
            if os.name != 'nt':
                fd = os.open(entry, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
                stack.callback(os.close, fd)
        yield path, fd


def _portable_target(target, cwd):
    try:
        return str(Path(target).relative_to(cwd))
    except ValueError:  # another drive or a deliberately external absolute target
        return target


def _unpack_target(target, cwd):
    if not isinstance(target, str) or not 0 < len(target) <= 4096 or '\x00' in target:
        raise ValueError('invalid checkpoint target')
    path = Path(target)
    if '..' in path.parts or (path.anchor and not path.is_absolute()):
        raise ValueError('invalid checkpoint target path')
    if local.display_path(target, abbreviate_home=False) != target:
        raise ValueError('checkpoint target contains sensitive text')
    return os.path.normpath(os.path.join(cwd, target))


def _file(path, fd, name):
    filename = 'task-' + name + '.json'  # also permits names like "con" on Windows
    return filename if fd is not None else os.path.join(path, filename)


def _load(path, fd, name, key, cwd):
    try:
        data = local.read_object(_file(path, fd, name),
                                 MAX_BYTES, no_links=True, dir_fd=fd)
    except FileNotFoundError as exc:
        raise ValueError(f'checkpoint {name} does not exist in this workspace') from exc
    if (set(data) != {'schema_version', 'workspace', 'name', 'scope'} or
            type(data['schema_version']) is not int or data['schema_version'] != 1 or
            data['workspace'] != key or data['name'] != name):
        raise ValueError('invalid checkpoint version, workspace or name')
    scope = data['scope']
    if not isinstance(scope, dict) or not isinstance(scope.get('targets'), list) or len(scope['targets']) > 20:
        raise ValueError('invalid checkpoint task scope')
    return validate(dict(scope, targets=[_unpack_target(t, cwd) for t in scope['targets']]))


def operate(args, file):
    cwd = os.path.abspath(os.path.expanduser(args.cwd or os.getcwd()))
    canonical = _canonical(cwd)
    if not os.path.isdir(cwd):
        raise ValueError('workspace must be an existing directory')
    key = sha256(os.fsencode(canonical)).hexdigest()
    name = args.name
    save = args.action == 'checkpoint'
    if args.action != 'checkpoints' and not tasks.NAME.fullmatch(name or ''):
        raise ValueError('--name must be a short lowercase identifier')
    if save:
        task = local.read_session(file).get('task')
        if not isinstance(task, dict) or not isinstance(task.get('cwd'), str) or _canonical(task['cwd']) != canonical:
            raise ValueError('checkpoint requires an active task in the selected workspace')
        scope = from_task(task)
        scope['targets'] = [_portable_target(t, task['cwd']) for t in scope['targets']]
        for target in scope['targets']:
            _unpack_target(target, cwd)  # refuse names that could not be restored exactly
    try:
        with _directory(key, save) as (path, fd):
            if args.action == 'checkpoints':
                names = sorted(n[5:-5] for n in os.listdir(fd if fd is not None else path)
                               if n.startswith('task-') and n.endswith('.json'))
                for item in names:
                    if not tasks.NAME.fullmatch(item):
                        raise ValueError('invalid checkpoint filename')
                    _load(path, fd, item, key, cwd)
                return {'checkpoints': [{'name': item} for item in names]}
            if save:
                destination = _file(path, fd, name)
                try:
                    store.write_json(destination, {'schema_version': 1, 'name': name, 'workspace': key,
                                                   'scope': scope}, create_only=True, dir_fd=fd)
                except FileExistsError as exc:
                    raise ValueError(f'checkpoint {name} already exists') from exc
                return {'name': name, 'workspace': cwd}
            scope = _load(path, fd, name, key, cwd)
    except FileNotFoundError as exc:
        if args.action == 'checkpoints':
            return {'checkpoints': []}
        raise ValueError(f'checkpoint {name} does not exist in this workspace') from exc
    with store.session_lock(file):
        state = local.read_session(file)
        prior = state.get('task')
        if prior is not None and (not isinstance(prior, dict) or not isinstance(prior.get('cwd'), str)
                                  or _canonical(prior['cwd']) != canonical):
            raise ValueError('destination session has an active task in a different or unknown workspace')
        task = tasks.create(state, scope['request'], scope['mode'], scope['operation'], cwd,
                            scope['targets'], scope['checks'], read_only=scope['read_only'],
                            task_constraints=scope['constraints'], contract=scope)
        store.write_json(file, state)
    return {'name': name, 'task': task, 'missing_checks': task['checks']}
