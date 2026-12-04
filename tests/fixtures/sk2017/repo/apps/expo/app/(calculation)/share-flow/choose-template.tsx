import { useState } from "react";
import { FlatList, Image, Pressable, Text, View } from "react-native";
import { router } from "expo-router";

import { PDF_TEMPLATES } from "../../../src/utils/pdf-templates";
import { useSavedTemplate } from "../../../src/hooks/share/useSavedTemplate";

export default function ChooseTemplateScreen() {
  const saved = useSavedTemplate();
  const [selected, setSelected] = useState(saved);

  return (
    <View testID="choose-template-screen">
      <FlatList
        data={PDF_TEMPLATES}
        keyExtractor={(t) => t.id}
        renderItem={({ item }) => (
          <Pressable testID={`choose-template-card-${item.id}`} onPress={() => setSelected(item.id)}>
            <Image source={item.thumbnail} />
            <Text>{item.label}</Text>
          </Pressable>
        )}
      />
      <Pressable
        testID="choose-template-use-button"
        onPress={() => router.push({ pathname: "/share-flow/preview", params: { templateId: selected } })}
      >
        <Text>Use template</Text>
      </Pressable>
    </View>
  );
}
