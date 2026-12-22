import {CommonModule} from '@angular/common';
import {Component, Input} from '@angular/core';
import {FormsModule} from '@angular/forms';

export interface GridCampaign {
    campaign: string;
    years: number[];
    profiles: string[];
    profile: string;
    mode: 'original' | 'calibrated';
    zoom: number;
    point?: {lat: number; lon: number};
    preparation?: 'queued' | 'recent' | 'unavailable';
}

export class GridSource {
    private readonly query = new URLSearchParams(window.location.search);
    campaign = this.query.get('campaign') || '';
    point = this.query.get('point') || '';
    stac = this.query.get('provider') === 'stac';
    active?: GridCampaign;
    busy = false;
    message = '';
    private pending?: AbortController;

    constructor(private readonly layer: 'landsat' | 's2_harmonized', private readonly refresh: () => void) {}

    destroy(): void {
        this.pending?.abort();
        this.pending = undefined;
    }

    legacy(): void {
        this.destroy();
        this.stac = this.busy = false;
        this.message = '';
        this.active = undefined;
        this.refresh();
    }

    async connect(): Promise<void> {
        this.destroy();
        const controller = this.pending = new AbortController();
        this.stac = this.busy = true;
        this.active = undefined;
        this.message = '';
        this.refresh();
        const campaign = this.campaign.trim();
        const point = this.point.trim();
        try {
            const response = await fetch('/api/layers/stac/grid', {
                method: 'POST', credentials: 'same-origin', redirect: 'error',
                signal: controller.signal, headers: {'Content-Type': 'application/json'},
                body: JSON.stringify({campaign_id: campaign, point_id: point || undefined, layer: this.layer})
            });
            if (!response.ok) {
                if (this.pending === controller) this.message = [401, 403].includes(response.status)
                    ? 'Verifique o acesso administrativo e a autorização da campanha.'
                    : 'Confira o sensor, a campanha e o ponto selecionados.';
                return;
            }
            const result: GridCampaign = await response.json();
            if (this.pending !== controller) return;
            if (result.campaign !== campaign || !result.years.length || !result.profiles.includes(result.profile)
                || !['original', 'calibrated'].includes(result.mode)) throw new Error();
            this.active = result;
            if (result.preparation === 'unavailable') this.message = 'Preparação regional indisponível. Leitura sob demanda ativa.';
            this.refresh();
        } catch {
            if (this.pending === controller) this.message = 'Não foi possível carregar a campanha STAC.';
        } finally {
            if (this.pending === controller) this.busy = false;
        }
    }

    tileUrl(legacy: string): string {
        if (!this.stac) return legacy;
        if (!this.active) throw new Error('Campanha STAC indisponível');
        return legacy.slice(legacy.indexOf('/api/layers/')) + '&provider=stac&campaign_id=' +
            encodeURIComponent(this.active.campaign);
    }
}

@Component({
    standalone: true,
    imports: [CommonModule, FormsModule],
    selector: 'app-grid-source',
    template: `
    <form class="flex flex-wrap gap-3 align-items-end mb-3" (ngSubmit)="source.connect()">
        <label>Campanha STAC
            <input class="p-inputtext block mt-1" name="campaign" required maxlength="200"
                   [(ngModel)]="source.campaign" [disabled]="source.busy">
        </label>
        <label>Ponto do TVI (opcional)
            <input class="p-inputtext block mt-1" name="point" maxlength="256"
                   [(ngModel)]="source.point" [disabled]="source.busy">
        </label>
        <button class="p-button" type="submit" [disabled]="source.busy || !source.campaign.trim()">Abrir STAC</button>
        <button class="p-button p-button-outlined" type="button" *ngIf="source.stac"
                (click)="source.legacy()">Voltar à fonte padrão</button>
    </form>
    <p role="status" *ngIf="source.busy">Consultando a campanha…</p>
    <p *ngIf="source.active as config">STAC · Microsoft · {{config.campaign}} ·
        {{config.mode === 'original' ? 'Original' : 'Calibrada'}}</p>
    <p role="alert" *ngIf="source.message">{{source.message}}</p>`
})
export class GridSourceComponent {
    @Input({required: true}) source!: GridSource;
}
