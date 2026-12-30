import {describe, expect, it, vi} from 'vitest';
import {renderToStaticMarkup} from 'react-dom/server';
import PreviewEditor, {type Take} from '../../pages/PreviewEditor';

vi.mock('../client', () => ({apiClient: {}, projectApi: {}, errorText: String}));

const video = {take: 'cut.mp4', title: '片段', path: '/project/cut.mp4', video_sha256: 'b'.repeat(64)};
const beat = {take: video.take, voice: 'silent', line: '先看这里。', start: 0.8, seconds: 1.6};
function render(takes: Take[], digest?: string) {
    return renderToStaticMarkup(<PreviewEditor id={1} takes={takes}
        initial={{title: '旧片', shots: [{...beat, video_sha256: digest}]}} close={() => {}}/>);
}

describe('saved trial edits', () => {
    it.each([
        [undefined, '旧剪辑未记录素材版本'],
        ['a'.repeat(64), '同名素材已被替换'],
    ] as const)('requires a decision for an unverified take (%s)', (digest, message) => {
        const html = render([video], digest);
        expect(html).toContain(message);
        expect(html).toContain('使用当前版本，保留剪点');
        expect(html).toContain('先看这里。');
        expect(html).toContain('0.8 秒起');
        expect(html).toMatch(/cut-save" disabled/);
    });

    it('allows an exact match and blocks missing sources without offering false recovery', () => {
        const exact = render([video], video.video_sha256);
        expect(exact).not.toContain('请核对第');
        expect(exact).not.toMatch(/cut-save" disabled/);
        const missing = render([], video.video_sha256);
        expect(missing).toContain('素材已失效，请重新选择或移除');
        expect(missing).not.toContain('使用当前版本');
        expect(missing).toMatch(/cut-save" disabled/);
    });
});
