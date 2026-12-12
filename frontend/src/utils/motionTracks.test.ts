import { describe, expect, it } from 'vitest';
import { insertPoint, pointAt } from './motionTracks';
import { prepareShotSpecification } from './shotSpecification';

const points = [{x: 0, y: 0.5, t: 0}, {x: 1, y: 1, t: 1}];
const motion_tracks = [{points}];

describe('分镜运动轨迹', () => {
    it('插入拐点并保持分段匀速', () => {
        const path = insertPoint(points, 0, false);
        expect(path[1]).toEqual({x: 0.5, y: 0.75, t: 0.5});
        expect(pointAt(path, 0.75)).toEqual({x: 0.75, y: 0.875, t: 0.75});
        expect(points).toHaveLength(2);
    });
    it('停留后从原位置继续移动', () => {
        const path = insertPoint(points, 0, true);
        expect(pointAt(path, 0.4)).toEqual({...points[0], t: 0.4});
        expect(pointAt(path, 0.75)).toEqual({x: 0.5, y: 0.75, t: 0.75});
        expect(prepareShotSpecification({motion_tracks: [{points: path}]}, [])?.motion_tracks).toEqual([{points: path}]);
    });
    it('保留清空轨迹的操作', () => {
        expect(prepareShotSpecification({motion_tracks: []}, [])?.motion_tracks).toEqual([]);
    });
    it.each([
        {motion_reference_video: 'walk.mp4'}, {performance_reference_audio: 'talk.wav'},
        {required_engine_capabilities: ['temporal_keyframes'] as const},
        {required_engine_capabilities: ['performance_control'] as const},
    ])('拒绝不兼容的驱动方式 %j', options => {
        expect(() => prepareShotSpecification({motion_tracks, ...options,
            required_engine_capabilities: [...(options.required_engine_capabilities || [])]}, [])).toThrow();
    });
    it.each([
        [points[0]], [points[0], {...points[1], t: 0}], [points[0], {...points[1], x: NaN}],
        [points[0], {...points[0], t: 1}], [points[0], {...points[1], y: 1.1}],
    ])('拒绝异常控制点 %j', (...invalid) => {
        expect(() => prepareShotSpecification({motion_tracks: [{points: invalid}]}, [])).toThrow();
    });
});
