import argparse
import getpass
import logging
import sys
import warnings
import os
from contextlib import closing
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime

import boto3
from botocore.config import Config
from botocore.exceptions import BotoCoreError, ClientError

ENDPOINT = 'https://eodata.dataspace.copernicus.eu'
AMS_ENDPOINT = 'https://eodata.ams.dataspace.copernicus.eu'
KEY = (
    'Sentinel-2/MSI/L1C/2024/08/19/'
    'S2A_MSIL1C_20240819T133141_N0511_R081_T22KFG_20240819T165054.SAFE/'
    'GRANULE/L1C_T22KFG_A047840_20240819T133604/IMG_DATA/T22KFG_20240819T133141_B04.jp2'
)
CODES = {
    'InvalidAccessKeyId', 'SignatureDoesNotMatch', 'AccessDenied', 'InvalidToken',
    'ExpiredToken', 'NoSuchKey', 'NoSuchBucket', 'RequestTimeTooSkewed',
    'AuthorizationHeaderMalformed', 'SlowDown', 'InvalidSecurity', 'InvalidArgument',
}


def compare_id(credentials):
    if not sys.stdin.isatty():
        print('Execute em um terminal interativo.')
        return 2
    with warnings.catch_warnings():
        warnings.simplefilter('error', getpass.GetPassWarning)
        try:
            value = getpass.getpass('Cole apenas o Access Key ID do painel (oculto): ')
        except (getpass.GetPassWarning, EOFError):
            print('Entrada oculta indisponível.')
            return 2
    if not value or value != value.strip():
        print('Entrada vazia ou com espaços nas extremidades.')
        return 2
    if value == credentials[0]:
        print('O ID coincide exatamente com o do cofre.')
        return 0
    if value == credentials[1]:
        print('O ID informado está no campo do segredo. Confira a ordem das chaves.')
    else:
        print('O ID informado difere do ID no cofre.')
    return 1


def main(compare_only=False, amsterdam=False):
    endpoint = AMS_ENDPOINT if amsterdam else ENDPOINT
    logging.disable(logging.CRITICAL)
    credentials = []
    for name in ('STAC_CDSE_ACCESS_KEY_ID', 'STAC_CDSE_SECRET_ACCESS_KEY'):
        value = os.getenv(name)
        if not value or not value.isascii() or not value.isprintable() or any(c.isspace() for c in value):
            print(name, 'ausente ou com caracteres inesperados. Nenhuma chamada enviada.')
            return 2
        credentials.append(value)
    if credentials[0] == credentials[1]:
        print('Identificador e segredo idênticos. Nenhuma chamada enviada.')
        return 2
    if compare_only:
        return compare_id(credentials)
    config = Config(signature_version='s3v4', s3={'addressing_style': 'path'},
                    connect_timeout=5, read_timeout=15, retries={'total_max_attempts': 1})
    try:
        with closing(boto3.session.Session().client(
            's3', region_name='default', endpoint_url=endpoint, config=config,
            aws_access_key_id=credentials[0], aws_secret_access_key=credentials[1],
        )) as client:
            attempts = 0

            def guard(request, **kwargs):
                nonlocal attempts
                attempts += 1
                if attempts != 1 or request.url != endpoint + '/eodata/' + KEY:
                    raise RuntimeError('Destino ou repetição bloqueados')

            client.meta.events.register('before-send.s3.GetObject', guard)
            result = client.get_object(Bucket='eodata', Key=KEY, Range='bytes=0-0')
            with closing(result['Body']) as body:
                status = result['ResponseMetadata']['HTTPStatusCode']
                if (status == 206 and result.get('ContentLength') == 1
                        and result.get('ContentRange', '').startswith('bytes 0-0/')
                        and len(body.read(1)) == 1):
                    print('Copernicus HTTP 206. Leitura direta de um byte confirmada.')
                    return 0
                print('Resposta parcial inválida. HTTP', status)
    except ClientError as exc:
        meta = exc.response['ResponseMetadata']
        code = exc.response.get('Error', {}).get('Code')
        print('Copernicus HTTP', meta['HTTPStatusCode'], code if code in CODES else 'Código não identificado')
        date = meta.get('HTTPHeaders', {}).get('date')
        if date:
            offset = parsedate_to_datetime(date) - datetime.now(timezone.utc)
            print('Diferença de relógio em segundos', round(offset.total_seconds()))
    except (BotoCoreError, RuntimeError, ValueError, OSError) as exc:
        print('Falha local ou de transporte', type(exc).__name__)
    return 1


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument('--ams', action='store_true', help='Usar somente o endpoint de Amsterdã')
    modes.add_argument('--compare-id', action='store_true', help='Conferir o identificador sem acessar a rede')
    args = parser.parse_args()
    raise SystemExit(main(args.compare_id, args.ams))
