import {GridSourceComponent} from './grid-source';
import { NgModule } from '@angular/core';
import { CommonModule } from '@angular/common';
import { MapGridRoutingModule } from './map-grid-routing.module';
import {MapGridComponent} from "./map-grid.component";
import {HomeComponent} from "./home.component";
import {CardModule} from "primeng/card";
import { PlotlyModule } from 'angular-plotly.js';
import * as PlotlyJS from 'plotly.js/dist/plotly.min.js';
import {SentinelTimeseriesComponent} from "./sentinel-timeseries/sentinel-timeseries.component";
import {LandsatTimeseriesComponent} from "./landsat-timeseries/landsat-timeseries.component";
import {ModisTimeseriesComponent} from "./modis-timeseries/modis-timeseries.component";
import {SentinelNdwiTimeseriesComponent} from "./sentinel-ndwi-timeseries/sentinel-ndwi-timeseries.component";
import {LandsatNdwiTimeseriesComponent} from "./landsat-ndwi-timeseries/landsat-ndwi-timeseries.component";
import {TabViewModule} from "primeng/tabview";
import {FormsModule} from "@angular/forms";
import {SelectButtonModule} from "primeng/selectbutton";
import {ButtonModule} from "primeng/button";
import {RippleModule} from "primeng/ripple";
import {TooltipModule} from "primeng/tooltip";
import {MapGridLandsatComponent} from "./map-grid-landsat/map-grid-landsat.component";
import {DropdownModule} from "primeng/dropdown";
import {TableModule} from "primeng/table";
import {PanelModule} from "primeng/panel";
import {ScreenStateModule} from "../screen-state/screen-state.module";

PlotlyModule.plotlyjs = PlotlyJS;
@NgModule({
    imports: [
        GridSourceComponent,
        CommonModule,
        MapGridRoutingModule,
        CardModule,
        PlotlyModule,
        ModisTimeseriesComponent,
        LandsatTimeseriesComponent,
        SentinelTimeseriesComponent,
        SentinelNdwiTimeseriesComponent,
        LandsatNdwiTimeseriesComponent,
        TabViewModule,
        FormsModule,
        SelectButtonModule,
        ButtonModule,
        RippleModule,
        TooltipModule,
        DropdownModule,
        TableModule,
        PanelModule,
        ScreenStateModule
    ],
    declarations: [
        HomeComponent,
        MapGridComponent,
        MapGridLandsatComponent
    ]
})
export class MapGridModule { }
