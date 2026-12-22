import {GridSource} from './grid-source';

describe('Integração do MapGrid com o STAC', () => {
    const legacy = 'https://tm{1-5}.lapig.iesa.ufg.br/api/layers/landsat/{x}/{y}/{z}?period=DRY&year=2024';
    const config = {campaign: 'a&b', mode: 'calibrated', years: [2024], profile: 'rgb', profiles: ['rgb']};

    it('usa a origem local sem expor o token e preserva a opção padrão', async () => {
        const request = spyOn(window, 'fetch').and.resolveTo(new Response(JSON.stringify(config)));
        const source = new GridSource('landsat', () => {});
        source.campaign = config.campaign;
        source.point = 'p';
        await source.connect();
        const [url, options] = request.calls.first().args;
        expect(url).toBe('/api/layers/stac/grid');
        expect(options?.credentials).toBe('same-origin');
        expect(options?.redirect).toBe('error');
        expect(JSON.parse(String(options?.body))).toEqual({campaign_id: 'a&b', point_id: 'p', layer: 'landsat'});
        expect(source.tileUrl(legacy)).toBe('/api/layers/landsat/{x}/{y}/{z}?period=DRY&year=2024&provider=stac&campaign_id=a%26b');
        source.legacy();
        expect(source.tileUrl(legacy)).toBe(legacy);
    });

    it('não usa a fonte padrão após recusa de acesso', async () => {
        spyOn(window, 'fetch').and.resolveTo(new Response(null, {status: 403}));
        const source = new GridSource('s2_harmonized', () => {});
        source.campaign = 'c';
        await source.connect();
        expect(source.active).toBeUndefined();
        expect(source.message).toContain('acesso');
        expect(() => source.tileUrl(legacy)).toThrow();
    });

    it('descarta respostas tardias ao mudar de fonte', async () => {
        let resolve!: (response: Response) => void;
        spyOn(window, 'fetch').and.returnValue(new Promise(done => resolve = done));
        const source = new GridSource('landsat', () => {});
        source.campaign = config.campaign;
        const loading = source.connect();
        source.legacy();
        resolve(new Response(JSON.stringify(config)));
        await loading;
        expect(source.active).toBeUndefined();
        expect(source.stac).toBeFalse();
    });
});
