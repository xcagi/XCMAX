import 'package:flutter_test/flutter_test.dart';

import 'package:xcagi_flutter_poc/src/data/deployment_modes_ssot.dart';

void main() {
  test('the default mode remains an available generated mode', () {
    expect(DeploymentModesSsot.defaultMode, 'safe');
    expect(
      DeploymentModesSsot.modeIds,
      contains(DeploymentModesSsot.defaultMode),
    );
  });

  for (final connection in const [
    'lan_direct',
    'public_relay_with_lan_fallback',
  ]) {
    test('$connection keeps its LAN preference after trimming', () {
      expect(DeploymentModesSsot.mobileConnectionPrefersLan(connection), isTrue);
      expect(
        DeploymentModesSsot.mobileConnectionPrefersLan('\t $connection \n'),
        isTrue,
      );
    });
  }

  test('empty, unknown and public-only connections have no LAN preference', () {
    for (final connection in const [
      '',
      ' \t\n',
      'unknown',
      'public_only',
      'public_relay_only',
    ]) {
      expect(
        DeploymentModesSsot.mobileConnectionPrefersLan(connection),
        isFalse,
        reason: 'connection "$connection"',
      );
    }
  });
}
