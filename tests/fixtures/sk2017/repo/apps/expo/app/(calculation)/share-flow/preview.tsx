import { useLocalSearchParams } from "expo-router";
import { Pressable, Text, View } from "react-native";
import Pdf from "react-native-pdf";

import { useSharePdf } from "../../../src/hooks/share/useSharePdf";

export default function SharePreviewScreen() {
  const { templateId, calculationId } = useLocalSearchParams<{ templateId: string; calculationId: string }>();
  // POST /api/calculations/:id/share/pdf with the chosen template.
  const { uri, share } = useSharePdf(calculationId, templateId);

  return (
    <View testID="share-preview-screen">
      {uri ? <Pdf source={{ uri }} testID="share-preview-pdf" /> : null}
      <Pressable testID="share-preview-send-button" onPress={share}>
        <Text>Share</Text>
      </Pressable>
    </View>
  );
}
