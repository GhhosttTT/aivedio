import json
import shutil
from pathlib import Path
from PIL import Image
from src.services.character_identity_service import load_identity_spec
from src.services.character_turnaround_album import CharacterTurnaroundAlbumService, PRODUCTION_TURNAROUND_VIEWS
from src.utils.storage import storage_manager

def reviewed_views(character, *, duplicate=False):
    """Synthetic only: matching receipts exercise validation, not image quality."""
    svc = CharacterTurnaroundAlbumService()
    root = storage_manager.base_path / 'characters' / str(character.project_id) / str(character.id)
    root.mkdir(parents=True, exist_ok=True)
    manifest_path = root / 'asset_pack.json'
    identity = svc._json_hash(load_identity_spec(character.visual_description))
    if manifest_path.exists():
        manifest = json.loads(manifest_path.read_text(encoding='utf-8'))
        reference = Path(manifest['reference_paths'][0])
    else:
        reference = root / 'reference_1.png'
        Image.new('RGB', (32,32), 'gray').save(reference)
        manifest = {'status':'frozen','distinctiveness':{'status':'passed'},'identity_spec_hash':identity,'reference_paths':[str(reference)],'reference_hashes':{str(reference):svc._file_hash(reference)}}
        manifest_path.write_text(json.dumps(manifest), encoding='utf-8')
    folder = root / 'turnaround_generated' / 'fixture'
    folder.mkdir(parents=True, exist_ok=True)
    views = {}
    for i, view in enumerate(PRODUCTION_TURNAROUND_VIEWS):
        color = (0 if duplicate else i*25, 100, 200)
        selected = folder / f'turnaround_{view}_selected.png'
        candidate = folder / f'turnaround_{view}_candidate_01.png'
        Image.new('RGB',(32,32),color).save(candidate)
        shutil.copy2(candidate,selected)
        gate = {'status':'passed'}
        r = {'status':'passed','require_vlm':True,'turnaround_view':view,'turnaround_gate':gate,'final_path':str(selected),'best_index':1,'candidates':[{'index':1,'status':'passed','turnaround_gate':gate,'path':str(candidate),'metrics':{'sha256':svc._file_hash(candidate)},'request':{'turnaround_view':view,'identity_spec_hash':identity,'reference_image':str(reference),'reference_sha256':svc._file_hash(reference)}}]}
        (folder / f'turnaround_{view}_quality.json').write_text(json.dumps(r),encoding='utf-8')
        views[view] = str(selected.resolve())
    return views
